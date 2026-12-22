# apps/epa_shop/sale_views.py

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.http import JsonResponse
from django.db import transaction
from apps.companies.models import Branch
from .models import (
    Smartphone, FeaturePhone, Electronic, Accessory, Unit, Sale, SaleItem,
    Customer, Owner, ReturnItem, BranchStock,
)
from django.contrib.contenttypes.models import ContentType
from django.db import models
from .utils import record_stock_movement
from decimal import Decimal
from decimal import Decimal, ROUND_HALF_UP
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from apps.companies.support_utils import get_active_company
import json
from datetime import timedelta
from django.db.models import Sum, Q
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from apps.mpesa.models import MpesaTransaction
from django.http import Http404
import openpyxl
from openpyxl.styles import Font, PatternFill
from apps.accounts.models import User
from django.http import HttpResponse
from uuid import UUID

# ==== NEW: sale service imports ====
from apps.epa_shop.services.sale_service import (
    SaleInput,
    SaleLineInput,
    SaleCreationError,
    create_sale,
    calculate_tax,
    _resolve_product,
    _snapshot_cogs,
)

# Backwards-compat alias — orders_views.py still imports SaleError
SaleError = SaleCreationError


# ============================================
# HELPER FUNCTION - User Role Checks
# ============================================

def is_admin_or_manager(user):
    """Check if user is admin, manager, or super admin"""
    return user.role in ['super_admin', 'company_admin', 'company_manager']


def get_user_branch(user):
    """Get the user's branch"""
    return user.branch if user else None


# ============================================
# STOCK HELPERS — keep BranchStock and total in sync
# ============================================

def _bump_product_stock(product, delta, branch=None):
    """
    Adjust `total_quantity_in_stock` and `BranchStock` by `delta` (+ or -).

    For unit-tracked products (Smartphone/FeaturePhone/Electronic), total is
    recomputed from the actual count of available units — for accessories
    it's incremented directly.

    Returns the new total_quantity_in_stock.
    """
    if product is None:
        return 0

    if hasattr(product, 'units'):
        # Smartphone / FeaturePhone / Electronic — total = count of available units
        product.total_quantity_in_stock = (
            product.units.filter(status='available').count()
        )
    else:
        product.total_quantity_in_stock = max(
            0, (product.total_quantity_in_stock or 0) + delta
        )
    product.save(update_fields=['total_quantity_in_stock'])

    if branch is not None:
        ct = ContentType.objects.get_for_model(product)
        bs, _ = BranchStock.objects.get_or_create(
            company=product.company,
            branch=branch,
            content_type=ct,
            object_id=product.id,
            defaults={'quantity_in_stock': 0},
        )
        bs.quantity_in_stock = max(0, (bs.quantity_in_stock or 0) + delta)
        bs.save(update_fields=['quantity_in_stock'])

    return product.total_quantity_in_stock


def _restore_unit_stock(unit):
    """Mark a sold unit back as available and clear its owner fields."""
    if unit is None:
        return
    unit.status = 'available'
    unit.owner = None
    unit.owner_name = ''
    unit.owner_phone = ''
    unit.sold_date = None
    unit.save(update_fields=[
        'status', 'owner', 'owner_name', 'owner_phone', 'sold_date',
    ])


# ============================================
# POS — PROCESS SALE (cart + settle pending)
# ============================================

@login_required
def process_sale(request):
    """
    Process a sale from the POS using product_code, or settle an existing
    pending sale (full or partial payment).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return JsonResponse(
                {'error': 'Please select a company in support mode'},
                status=400,
            )
        return JsonResponse({'error': 'No company assigned'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON data'}, status=400)

    # ==========================================
    # SETTLE AN EXISTING PENDING SALE
    # ==========================================
    sale_id = data.get('sale_id')
    action = data.get('action')

    if sale_id and action == 'settle_pending':
        try:
            sale = Sale.objects.get(id=sale_id, company=company)

            total = Decimal(str(sale.net_amount or 0))
            already_paid = Decimal(str(getattr(sale, 'paid_amount', 0) or 0))
            remaining = max(Decimal('0.00'), total - already_paid)

            raw_amount = data.get('amount_paid')
            if raw_amount is None:
                raw_amount = data.get('paid_amount')
            if raw_amount is None:
                raw_amount = data.get('amount_paid_now')

            if raw_amount is None:
                return JsonResponse(
                    {'error': 'amount_paid is required to settle a pending sale.'},
                    status=400,
                )

            try:
                amount_now = Decimal(str(raw_amount))
                if amount_now <= 0:
                    raise ValueError
            except (ValueError, TypeError, ArithmeticError):
                return JsonResponse({'error': 'Invalid amount_paid.'}, status=400)

            if remaining <= Decimal('0.00') and sale.payment_status == 'paid':
                return JsonResponse({
                    'success': True,
                    'message': 'Sale is already fully paid.',
                    'sale_id': sale.id,
                    'sale_number': sale.company_sale_id,
                    'payment_status': 'paid',
                    'paid_amount': float(already_paid),
                    'balance_due': 0.0,
                    'total': float(total),
                })

            if amount_now > remaining + Decimal('0.01'):
                return JsonResponse(
                    {'error': f'Amount exceeds remaining balance of KSh {remaining:.2f}.'},
                    status=400,
                )

            new_paid = (already_paid + amount_now).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            new_balance = max(Decimal('0.00'), total - new_paid).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            new_status = 'paid' if new_balance <= Decimal('0.01') else 'partially_paid'

            sale.paid_amount = new_paid
            sale.balance_due = new_balance
            sale.payment_status = new_status
            sale.payment_method = (
                data.get('payment_method') or sale.payment_method or 'cash'
            )
            if data.get('payment_reference'):
                sale.payment_reference = data.get('payment_reference')
            if data.get('customer_name'):
                sale.customer_name = data.get('customer_name')
            if data.get('customer_phone'):
                sale.customer_phone = data.get('customer_phone')
            if data.get('customer_email'):
                sale.customer_email = data.get('customer_email')

            sale.save()

            msg = (
                'Sale fully paid!'
                if new_status == 'paid'
                else f'Partial payment received. Balance: KSh {new_balance:.2f}'
            )

            return JsonResponse({
                'success': True,
                'message': msg,
                'sale_id': sale.id,
                'sale_number': sale.company_sale_id,
                'payment_status': new_status,
                'paid_amount': float(new_paid),
                'balance_due': float(new_balance),
                'total': float(total),
            })

        except Sale.DoesNotExist:
            return JsonResponse({'error': 'Pending sale not found'}, status=404)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return JsonResponse({'error': str(e)}, status=500)

    # ==========================================
    # CREATE A BRAND NEW SALE
    # ==========================================
    branch_id         = data.get('branch_id')
    customer_name     = (data.get('customer_name') or 'Walk-in Customer').strip()
    customer_phone    = (data.get('customer_phone') or '').strip()
    customer_email    = (data.get('customer_email') or '').strip()
    items             = data.get('items', []) or []
    payment_method    = data.get('payment_method', 'cash')
    payment_status    = data.get('payment_status', 'paid')
    payment_reference = (data.get('payment_reference') or '').strip() or None

    if not branch_id:
        return JsonResponse({'error': 'Branch is required'}, status=400)
    if not items:
        return JsonResponse({'error': 'No items in cart'}, status=400)
    if payment_status not in ('paid', 'pending', 'partially_paid'):
        return JsonResponse({'error': 'Invalid payment status'}, status=400)

    branch = Branch.objects.filter(id=branch_id, company=company).first()
    if not branch:
        return JsonResponse({'error': 'Branch not found'}, status=404)

    paid_now = None
    raw_paid_now = data.get('paid_amount')
    if raw_paid_now is None:
        raw_paid_now = data.get('amount_paid_now')
    if raw_paid_now is not None:
        try:
            paid_now = Decimal(str(raw_paid_now))
            if paid_now < 0:
                raise ValueError
        except (ValueError, TypeError, ArithmeticError):
            return JsonResponse({'error': 'Invalid paid_amount.'}, status=400)

    lines = []
    for idx, item in enumerate(items, start=1):
        code = (item.get('product_code') or '').strip()
        if not code:
            return JsonResponse({'error': f'Row {idx}: product code required'}, status=400)
        product, kind, _ = _resolve_product(company, code)
        if not product:
            return JsonResponse({'error': f'Row {idx}: product "{code}" not found'}, status=404)
        try:
            qty = int(item.get('quantity', 1) or 1)
            price = Decimal(str(item.get('price', 0) or 0))
        except (ValueError, TypeError, ArithmeticError):
            return JsonResponse({'error': f'Row {idx}: invalid quantity or price'}, status=400)
        lines.append(SaleLineInput(
            product_kind=kind.lower(),
            product_code=code,
            quantity=qty,
            unit_price=price,
            unit_identifier=item.get('unit_identifier') or None,
        ))

    pos_user = request.user
    pos_cashier = request.session.get('pos_cashier') or {}
    pos_cashier_id = pos_cashier.get('id')
    if pos_cashier_id:
        _u = User.objects.filter(pk=pos_cashier_id).first()
        if _u:
            pos_user = _u

    try:
        sale = create_sale(SaleInput(
            company=company,
            branch=branch,
            user=pos_user,
            customer_name=customer_name,
            customer_phone=customer_phone,
            customer_email=customer_email,
            payment_method=payment_method,
            payment_status=payment_status,
            payment_reference=payment_reference,
            lines=lines,
            sale_date=timezone.now(),
        ))
    except SaleCreationError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)

    try:
        total = Decimal(str(sale.net_amount or 0))
        if paid_now is None:
            if sale.payment_status == 'paid':
                paid_now = total
            else:
                paid_now = Decimal('0.00')
        else:
            if paid_now > total:
                paid_now = total

        paid_now = paid_now.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        balance = max(Decimal('0.00'), total - paid_now).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        final_status = 'paid' if balance <= Decimal('0.01') else 'partially_paid'

        Sale.objects.filter(pk=sale.pk).update(
            paid_amount=paid_now,
            balance_due=balance,
            payment_status=final_status,
        )
        sale.refresh_from_db()
    except Exception as e:
        import traceback
        traceback.print_exc()

    response_msg = (
        'Sale completed successfully!' if sale.payment_status == 'paid'
        else (
            'Sale saved as partially paid.'
            if sale.payment_status == 'partially_paid'
            else 'Sale saved as PENDING.'
        )
    )

    return JsonResponse({
        'success': True,
        'message': response_msg,
        'sale_id': sale.id,
        'sale_number': sale.company_sale_id,
        'payment_status': sale.payment_status,
        'paid_amount': float(getattr(sale, 'paid_amount', 0) or 0),
        'balance_due': float(getattr(sale, 'balance_due', 0) or 0),
        'subtotal': float(sale.total_amount),
        'tax': float(sale.tax),
        'total': float(sale.net_amount),
        'items_count': len(lines),
        'customer': sale.customer_name,
    })


# ============================================
# FIELD-MAPPING HELPERS
# ============================================

def _model_fields(model):
    return {f.name for f in model._meta.get_fields()}

def _pick_field(model, candidates):
    fields = _model_fields(model)
    for c in candidates:
        if c in fields:
            return c
    return None

def _customer_kwargs(customer_name, customer_phone, customer_email, customer_id_number, next_of_keen_name, next_of_keen_phone):
    kwargs = {}
    f = _pick_field(Customer, ['full_name', 'name'])
    if f: kwargs[f] = customer_name
    f = _pick_field(Customer, ['phone_number', 'phone'])
    if f: kwargs[f] = customer_phone
    if 'email' in _model_fields(Customer):
        kwargs['email'] = customer_email
    f = _pick_field(Customer, ['national_id', 'id_number'])
    if f: kwargs[f] = customer_id_number
    f = _pick_field(Customer, ['next_of_kin_name', 'next_of_keen_name'])
    if f: kwargs[f] = next_of_keen_name
    f = _pick_field(Customer, ['next_of_kin_phone', 'next_of_keen_phone'])
    if f: kwargs[f] = next_of_keen_phone
    f = _pick_field(Customer, ['address', 'location', 'notes'])
    if f:
        kwargs[f] = f"ID: {customer_id_number} | Next of Keen: {next_of_keen_name} | NOK Phone: {next_of_keen_phone}"
    if 'is_active' in _model_fields(Customer):
        kwargs['is_active'] = True
    return kwargs

def _owner_kwargs(customer_name, customer_phone, customer_email, customer_id_number, next_of_keen_name, next_of_keen_phone):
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
    fields = _model_fields(Customer)
    if 'phone_number' in fields:
        obj = Customer.objects.filter(company=company, phone_number=phone).first()
        if obj: return obj
    if 'phone' in fields:
        return Customer.objects.filter(company=company, phone_number=phone).first()
    return None

def _lookup_owner(company, phone):
    fields = _model_fields(Owner)
    if 'phone_number' in fields:
        obj = Owner.objects.filter(company=company, phone=phone).first()
        if obj: return obj
    if 'phone' in fields:
        return Owner.objects.filter(company=company, phone=phone).first()
    return None

def _safe_order_customers(qs):
    fields = _model_fields(Customer)
    if 'full_name' in fields:
        return qs.order_by('full_name')
    if 'name' in fields:
        return qs.order_by('name')
    return qs.order_by('-created_at')


def _update_customer_fields(customer, customer_name, customer_phone, customer_email,
                            customer_id_number=None, next_of_keen_name=None,
                            next_of_keen_phone=None):
    """Update only the fields that actually exist on the Customer model."""
    if customer is None:
        return
    name_f = _pick_field(Customer, ['full_name', 'name'])
    if name_f and customer_name:
        setattr(customer, name_f, customer_name)
    phone_f = _pick_field(Customer, ['phone_number', 'phone'])
    if phone_f and customer_phone:
        setattr(customer, phone_f, customer_phone)
    if 'email' in _model_fields(Customer) and customer_email and not customer.email:
        customer.email = customer_email
    if customer_id_number:
        id_f = _pick_field(Customer, ['national_id', 'id_number'])
        if id_f:
            setattr(customer, id_f, customer_id_number)
    if next_of_keen_name:
        nok_n = _pick_field(Customer, ['next_of_kin_name', 'next_of_keen_name'])
        if nok_n:
            setattr(customer, nok_n, next_of_keen_name)
    if next_of_keen_phone:
        nok_p = _pick_field(Customer, ['next_of_kin_phone', 'next_of_keen_phone'])
        if nok_p:
            setattr(customer, nok_p, next_of_keen_phone)
    customer.save()


# ============================================
# SALE LIST
# ============================================

@login_required
def sale_list(request):
    """List all sales with pagination + branch filter + live stats (paid-only revenue)."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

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

    sales_queryset = Sale.objects.filter(company=company)

    if not is_admin and request.user.branch:
        sales_queryset = sales_queryset.filter(branch=request.user.branch)

    if not can_view_all:
        today = timezone.localdate()
        sales_queryset = sales_queryset.filter(sale_date__date=today)

    branch_id = request.GET.get('branch', '').strip()
    selected_branch = None
    if branch_id and branch_id.isdigit():
        selected_branch = Branch.objects.filter(id=int(branch_id), company=company).first()
        if selected_branch:
            sales_queryset = sales_queryset.filter(branch=selected_branch)

    date_from = request.GET.get('from', '').strip()
    date_to   = request.GET.get('to', '').strip()
    if date_from:
        sales_queryset = sales_queryset.filter(sale_date__date__gte=date_from)
    if date_to:
        sales_queryset = sales_queryset.filter(sale_date__date__lte=date_to)

    search_query = request.GET.get('search', '').strip()
    if search_query:
        sales_queryset = sales_queryset.filter(
            Q(customer_name__icontains=search_query) |
            Q(company_sale_id__icontains=search_query) |
            Q(payment_method__icontains=search_query) |
            Q(payment_status__icontains=search_query)
        )

    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    def _revenue(qs):
        paid_full = qs.filter(payment_status='paid').aggregate(
            s=Sum('net_amount')
        )['s'] or 0
        partial_paid = qs.filter(payment_status='partially_paid').aggregate(
            s=Sum('paid_amount')
        )['s'] or 0
        return paid_full + partial_paid

    stats = {
        'total_revenue': _revenue(sales_queryset),
        'today_revenue': _revenue(sales_queryset.filter(sale_date__date=today)),
        'week_revenue':  _revenue(sales_queryset.filter(sale_date__date__gte=week_start)),
        'month_revenue': _revenue(sales_queryset.filter(sale_date__date__gte=month_start)),
        'total_sales_count': sales_queryset.filter(
            payment_status__in=['paid', 'partially_paid']
        ).count(),
    }

    sales_queryset = sales_queryset.order_by('-sale_date')
    total_count = sales_queryset.count()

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

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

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


# ============================================
# SINGLE ITEM SALE — Create page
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
# PRODUCT SEARCH — Autocomplete
# ============================================

@login_required
def sale_search_units(request):
    """Search available units by identifier OR product fields.
    If product_code is provided, restrict results to that exact product."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    query        = request.GET.get('q', '').strip()
    product_code = request.GET.get('product_code', '').strip()

    if not query and not product_code:
        return JsonResponse({'results': []})

    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    units_qs = Unit.objects.filter(status='available').select_related(
        'smartphone', 'featurephone', 'electronic', 'branch'
    )

    if is_admin:
        units_qs = units_qs.filter(
            models.Q(smartphone__company=company)
            | models.Q(featurephone__company=company)
            | models.Q(electronic__company=company)
        )
    else:
        if getattr(request.user, 'branch', None):
            units_qs = units_qs.filter(branch=request.user.branch)

    if product_code:
        units_qs = units_qs.filter(
            models.Q(smartphone__product_code=product_code) |
            models.Q(featurephone__product_code=product_code) |
            models.Q(electronic__product_code=product_code)
        )

    if query:
        units_qs = units_qs.filter(
            models.Q(identifier__icontains=query)
            | models.Q(smartphone__name__icontains=query)
            | models.Q(smartphone__brand__icontains=query)
            | models.Q(smartphone__model__icontains=query)
            | models.Q(smartphone__product_code__icontains=query)
            | models.Q(featurephone__name__icontains=query)
            | models.Q(featurephone__brand__icontains=query)
            | models.Q(featurephone__model__icontains=query)
            | models.Q(featurephone__product_code__icontains=query)
            | models.Q(electronic__name__icontains=query)
            | models.Q(electronic__brand__icontains=query)
            | models.Q(electronic__model_number__icontains=query)
            | models.Q(electronic__product_code__icontains=query)
        )

    units = units_qs[:30]

    results = []
    for unit in units:
        branch_name = unit.branch.name if getattr(unit, 'branch', None) else ''
        if unit.smartphone:
            product = unit.smartphone
            product_type = 'Smartphone'
            product_info = {
                'name': product.display_name,
                'brand': product.brand,
                'model': product.model,
                'product_code': product.product_code,
                'selling_price': float(product.selling_price or 0),
                'specs': f"{product.ram} RAM, {product.storage_capacity} Storage",
                'branch_name': branch_name,
            }
        elif unit.featurephone:
            product = unit.featurephone
            product_type = 'FeaturePhone'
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
            'branch_name': branch_name,
        })

    return JsonResponse({'results': results})


# ============================================
# SINGLE ITEM SALE — Process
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
        unit = Unit.objects.filter(id=unit_id).select_related(
            'smartphone', 'featurephone', 'electronic', 'branch',
        ).first()
        if not unit:
            raise SaleCreationError(f'Unit "{unit_id}" not found.', status=404)
        if unit.status != 'available':
            raise SaleCreationError(f'Unit "{unit.identifier}" is not available.')

        if unit.smartphone:
            product = unit.smartphone
        elif unit.featurephone:
            product = unit.featurephone
        elif unit.electronic:
            product = unit.electronic
        else:
            raise SaleCreationError('Invalid product attached to this unit.')

        if product.company_id != company.id:
            raise SaleCreationError('Product does not belong to this company.', status=403)

        branch = None
        if branch_id:
            branch = Branch.objects.filter(id=branch_id, company=company).first()
            if not branch:
                raise SaleCreationError('Branch not found.', status=404)
        if not branch:
            branch = unit.branch
        if not branch:
            raise SaleCreationError('No branch assigned to this product.')

        existing_customer = _lookup_customer(company, customer_phone)
        if not existing_customer:
            c_kwargs = _customer_kwargs(
                customer_name, customer_phone, customer_email,
                customer_id_number, next_of_keen_name, next_of_keen_phone,
            )
            c_kwargs['company'] = company
            if 'branch' in _model_fields(Customer):
                c_kwargs['branch'] = branch
            Customer.objects.create(**c_kwargs)
        else:
            _update_customer_fields(
                existing_customer, customer_name, customer_phone, customer_email,
                customer_id_number, next_of_keen_name, next_of_keen_phone,
            )

        existing_owner = _lookup_owner(company, customer_phone)
        if not existing_owner:
            o_kwargs = _owner_kwargs(
                customer_name, customer_phone, customer_email,
                customer_id_number, next_of_keen_name, next_of_keen_phone,
            )
            o_kwargs['company'] = company
            if 'branch' in _model_fields(Owner):
                o_kwargs['branch'] = branch
            owner = Owner.objects.create(**o_kwargs)
        else:
            o_fields = _model_fields(Owner)
            name_f = _pick_field(Owner, ['full_name', 'name'])
            if name_f and customer_name and getattr(existing_owner, name_f) != customer_name:
                setattr(existing_owner, name_f, customer_name)
            if 'email' in o_fields and customer_email and not existing_owner.email:
                existing_owner.email = customer_email
            id_f = _pick_field(Owner, ['national_id', 'id_number'])
            if id_f and customer_id_number and not getattr(existing_owner, id_f):
                setattr(existing_owner, id_f, customer_id_number)
            existing_owner.save()
            owner = existing_owner

        paid_methods = {'cash', 'm-pesa', 'mpesa', 'bank_transfer', 'card'}
        payment_status = 'paid' if sale_type in paid_methods else 'pending'

        if unit.smartphone_id:
            kind = 'smartphone'
        elif unit.featurephone_id:
            kind = 'featurephone'
        else:
            kind = 'electronic'

        sale = create_sale(SaleInput(
            company=company,
            branch=branch,
            user=request.user,
            customer_name=customer_name,
            customer_phone=customer_phone,
            customer_email=customer_email,
            payment_method=sale_type,
            payment_status=payment_status,
            payment_reference=payment_reference,
            lines=[SaleLineInput(
                product_kind=kind,
                product_code=product.product_code,
                quantity=1,
                unit_price=sale_price,
                unit_identifier=unit.identifier,
            )],
            sale_date=timezone.now(),
        ))

        unit.owner = owner
        unit.save(update_fields=['owner'])

        return JsonResponse({
            'success': True,
            'sale_id': sale.id,
            'payment_status': sale.payment_status,
            'message': (
                f'Sale completed successfully! Receipt #{sale.company_sale_id}'
                if sale.payment_status == 'paid'
                else f'Sale saved as PENDING. Ref #{sale.company_sale_id}'
            ),
            'redirect_url': f'/epa_shop/sale/receipt-2/{sale.id}/',
        })

    except SaleCreationError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def sale_receipt_2(request, pk):
    company, is_viewing_company = get_active_company(request)
    sale = get_object_or_404(
        Sale.objects.select_related('company', 'branch', 'sold_by', 'customer'),
        pk=pk, company=company,
    )
    sale_items = SaleItem.objects.filter(sale=sale).select_related('unit')
    from apps.companies.settings_views import get_company_settings
    receipt_settings = get_company_settings(company).get('receipt', {})

    return render(request, 'epa_shop/sale_receipt_2.html', {
        'sale': sale,
        'sale_items': sale_items,
        'company': company,
        'receipt_settings': receipt_settings,
        'is_viewing_company': is_viewing_company,
    })




# ============================================
# SALE RECEIPT
# ============================================

@login_required
@xframe_options_sameorigin
def sale_receipt(request, pk):
    """Generate and return sale receipt HTML page."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    pk_str = str(pk).strip()
    sale = None

    if pk_str.isdigit():
        sale = Sale.objects.filter(pk=int(pk_str), company=company).first()

    if not sale:
        sale = Sale.objects.filter(
            company_sale_id=pk_str, company=company
        ).first()

    if not sale:
        try:
            UUID(pk_str)
            sale = Sale.objects.filter(
                client_uuid=pk_str, company=company
            ).first()
        except (ValueError, TypeError, AttributeError):
            pass

    if not sale:
        sale = Sale.objects.filter(
            local_receipt_number=pk_str, company=company
        ).first()

    if not sale:
        raise Http404(f'Sale "{pk_str}" not found.')

    if not is_viewing_company and not is_admin_or_manager(request.user):
        user_branch = get_user_branch(request.user)
        if user_branch and sale.branch and sale.branch.id != user_branch.id:
            messages.error(request, 'You do not have permission to view receipts from other branches.')
            return redirect('/epa_shop/sales/')

    items = sale.items.all()

    # --------------------------------------------------------------
    # Build receipt_settings: same dict the Settings form saves to,
    # normalized so every toggle the template reads has a real value.
    # --------------------------------------------------------------
    from apps.companies.settings_views import get_company_settings
    company_settings = get_company_settings(company)
    receipt_cfg = company_settings.get('receipt', {}) or {}
    payment_cfg = company_settings.get('payment', {}) or {}

    # Defaults — must match the Settings form field names exactly.
    receipt_defaults = {
        # Header / footer
        'receipt_company_name': company.name or '',
        'receipt_phone': company.phone or '',
        'receipt_address': company.address or '',
        'receipt_email': company.email or '',
        'receipt_header': '',
        'receipt_footer': '',
        'thank_you_message': 'Thank you for your business!',
        'receipt_title': 'Fiscal Receipt',
        'receipt_font_size': 15,

        # Display options
        'show_logo': True,
        'show_company_name': True,
        'show_branch': True,
        'show_company_email': False,
        'show_company_phone': True,
        'show_company_pin': False,
        'show_receipt_title': False,
        'show_receipt_header': False,
        'show_receipt_footer': False,
        'show_thank_you': True,
        'show_receipt_info': True,
        'show_customer_details': True,
        'show_customer_phone': True,
        'show_customer_id': False,
        'show_next_of_kin': False,
        'show_next_of_kin_phone': False,
        'show_items': True,
        'show_subtotal': True,
        'show_vat': False,
        'show_totals': True,
        'show_payment_method': True,
        'show_payment_status': False,
        'show_signature': False,
        'include_barcode': False,
        'show_sale_barcode': False,
        'auto_print': False,

        # Payment stamp
        'show_payment_stamp': True,
        'stamp_show_date': True,
        'stamp_style': 'watermark',
    }

    receipt_settings = {**receipt_defaults, **receipt_cfg}

    # Defensive: if tax is enabled at the payment level, mirror it into
    # show_vat so the receipt reflects the company's tax switch even if
    # the receipt-level checkbox was never saved.
    if not receipt_cfg.get('show_vat') and payment_cfg.get('enable_tax'):
        receipt_settings['show_vat'] = True

    # Normalize booleans (form may store "on"/"true"/1/"" as strings).
    _bool_keys = [
        'show_logo', 'show_company_name', 'show_branch', 'show_company_email',
        'show_company_phone', 'show_company_pin', 'show_receipt_title',
        'show_receipt_header', 'show_receipt_footer', 'show_thank_you',
        'show_receipt_info', 'show_customer_details', 'show_customer_phone',
        'show_customer_id', 'show_next_of_kin', 'show_next_of_kin_phone',
        'show_items', 'show_subtotal', 'show_vat', 'show_totals',
        'show_payment_method', 'show_payment_status', 'show_signature',
        'include_barcode', 'show_sale_barcode', 'auto_print',
        'show_payment_stamp', 'stamp_show_date',
    ]
    for k in _bool_keys:
        v = receipt_settings.get(k)
        if isinstance(v, str):
            receipt_settings[k] = v.strip().lower() in ('1', 'true', 'on', 'yes')
        else:
            receipt_settings[k] = bool(v)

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

    if not is_viewing_company and not is_admin_or_manager(request.user):
        user_branch = get_user_branch(request.user)
        if user_branch and sale.branch and sale.branch.id != user_branch.id:
            messages.error(request, 'You do not have permission to view receipts from other branches.')
            return redirect('/epa_shop/sales/')

    items = sale.items.all()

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
# SALE RECEIPT DATA JSON
# ============================================

@login_required
def sale_receipt_data_json(request, pk):
    """Fetch raw sale data for the POS to build the receipt."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    sale = None
    if str(pk).isdigit():
        sale = Sale.objects.filter(id=int(pk), company=company).first()
    if not sale:
        sale = Sale.objects.filter(company_sale_id=pk, company=company).first()
    if not sale:
        return JsonResponse({'error': 'Sale not found'}, status=404)

    cashier_name = 'System'
    if sale.sold_by:
        cashier_name = sale.sold_by.get_full_name() or sale.sold_by.username

    items = []
    for item in sale.items.all():
        items.append({
            'name': item.item_name or item.item_sku,
            'product_code': item.item_sku,
            'quantity': item.quantity,
            'price': float(item.unit_price),
            'unit': item.unit.identifier if item.unit else '',
        })

    return JsonResponse({
        'receipt_number': sale.company_sale_id,
        'sale_date': sale.sale_date.isoformat(),
        'customer_name': sale.customer_name or 'Walk-in',
        'customer_phone': sale.customer_phone or '',
        'cashier_name': cashier_name,
        'payment_method': sale.payment_method,
        'payment_reference': getattr(sale, 'payment_reference', ''),
        'branch_name': sale.branch.name if sale.branch else 'Main',
        'total': float(sale.net_amount),
        'items': items,
    })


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
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    sales = Sale.objects.filter(company=company).order_by('-sale_date')

    paid_total = sales.filter(payment_status='paid').aggregate(
        s=Sum('net_amount'))['s'] or 0
    partial_total = sales.filter(payment_status='partially_paid').aggregate(
        s=Sum('paid_amount'))['s'] or 0

    context = {
        'sales': sales,
        'total_count': sales.count(),
        'total_revenue': paid_total + partial_total,
        'page_title': 'Sales History',
        'page_subtitle': 'All completed sales',
    }
    return render(request, 'epa_shop/sale_history.html', context)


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

    branch_id = request.GET.get('branch', '').strip()
    if branch_id and branch_id.isdigit():
        sales_queryset = sales_queryset.filter(branch_id=int(branch_id))

    date_from = request.GET.get('from', '').strip()
    date_to   = request.GET.get('to', '').strip()
    if date_from:
        sales_queryset = sales_queryset.filter(sale_date__date__gte=date_from)
    if date_to:
        sales_queryset = sales_queryset.filter(sale_date__date__lte=date_to)

    sales_queryset = sales_queryset.select_related('branch', 'sold_by').prefetch_related('items').order_by('-sale_date')

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"

    headers = [
        'Sale ID', 'Customer Name', 'Customer Phone', 'Items',
        'Total Amount', 'Tax', 'Net Amount', 'Profit Amount', 'Payment Method',
        'Payment Status', 'Sale Date', 'Sold By', 'Branch'
    ]
    ws.append(headers)

    header_font = Font(bold=True)
    header_fill = PatternFill(start_color="87CEEB", end_color="87CEEB", fill_type="solid")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill

    for sale in sales_queryset:
        sold_by_name = ""
        if sale.sold_by:
            sold_by_name = sale.sold_by.get_full_name() or sale.sold_by.username

        total_cost = sale.cogs_amount or Decimal('0.00')

        if total_cost == 0:
            for item in sale.items.all():
                line_cogs = getattr(item, 'cogs_amount', None)
                if line_cogs is not None and line_cogs > 0:
                    total_cost += line_cogs
                else:
                    total_cost += (
                        item.unit_price * Decimal('0.7') * item.quantity
                    ).quantize(Decimal('0.01'))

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
# GET UNIT BY IDENTIFIER (Quick Scan)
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
            'smartphone', 'featurephone', 'electronic', 'branch'
        ).first()

        if not unit:
            return JsonResponse({'error': f'Unit "{identifier}" not found'}, status=404)

        unit_company = None
        unit_branch = None

        if unit.smartphone:
            unit_company = unit.smartphone.company
            unit_branch = unit.branch
        elif unit.featurephone:
            unit_company = unit.featurephone.company
            unit_branch = unit.branch
        elif unit.electronic:
            unit_company = unit.electronic.company
            unit_branch = unit.branch
        else:
            return JsonResponse({'error': 'Invalid product type'}, status=400)

        if not unit_company or unit_company.id != company.id:
            return JsonResponse({'error': 'Unit not found in your company'}, status=404)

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

        if unit.smartphone:
            product = unit.smartphone
            product_type = 'Smartphone'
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
                'stock': 1,
                'image': product.image.url if product.image else None,
            }
        elif unit.featurephone:
            product = unit.featurephone
            product_type = 'FeaturePhone'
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
                'stock': 1,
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
                'stock': 1,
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
# CREATE SALE FROM UNIT (Legacy — DEPRECATED)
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
        if unit.smartphone:
            product = unit.smartphone
            product_type = 'Smartphone'
        elif unit.featurephone:
            product = unit.featurephone
            product_type = 'FeaturePhone'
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

            pos_cashier_user = request.user
            pos_cashier = request.session.get('pos_cashier') or {}
            pos_cashier_id = pos_cashier.get('id')
            if pos_cashier_id:
                _u = User.objects.filter(pk=pos_cashier_id).first()
                if _u:
                    pos_cashier_user = _u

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
                    sold_by=pos_cashier_user,
                    sale_date=timezone.now()
                )

                unit_to_sell.status = 'sold'
                unit_to_sell.sold_date = timezone.now()
                unit_to_sell.owner_name = customer_name
                unit_to_sell.owner_phone = customer_phone
                unit_to_sell.save(update_fields=[
                    'status', 'sold_date', 'owner_name', 'owner_phone',
                ])

                previous_quantity = _bump_product_stock(product, -1, branch=branch)

                record_stock_movement(
                    product=product,
                    movement_type='sale',
                    quantity=-1,
                    previous_quantity=previous_quantity + 1,
                    new_quantity=product.total_quantity_in_stock,
                    branch=branch,
                    unit=unit_to_sell,
                    reference_id=f"SALE-{sale.id}",
                    reference_model='Sale',
                    notes=f"Sale - {customer_name}",
                    performed_by=pos_cashier_user,
                )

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
                    unit_cost=unit_cost,
                    cogs_amount=line_cogs,
                )

                Sale.objects.filter(pk=sale.pk).update(cogs_amount=line_cogs)
                sale.cogs_amount = line_cogs

                if customer:
                    customer.save()

                messages.success(request, f'Sale completed successfully! Receipt #{sale.company_sale_id}')
                return redirect(f'/epa_shop/sale/receipt/{sale.id}/')

        except Exception as e:
            messages.error(request, f'Error processing sale: {str(e)}')
            import traceback
            traceback.print_exc()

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
# SALE EDIT
# ============================================

@login_required
def sale_edit(request, pk):
    """Edit sale details — supports changing product code, unit (IMEI/Serial),
    branch, customer, next-of-kin, price, payment method, and status.
    Sale ID (company_sale_id) is never editable."""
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

    sale_items = list(sale.items.select_related('unit').all())

    first_item = sale_items[0] if sale_items else None
    initial_product_code = (first_item.item_sku or '') if first_item else ''
    initial_unit_identifier = ''
    if first_item and first_item.unit:
        initial_unit_identifier = first_item.unit.identifier

    def _ctx(extra=None):
        ctx = {
            'sale': sale,
            'sale_items': sale_items,
            'branches': branches,
            'default_price': sale.net_amount,
            'edit_product_code': initial_product_code,
            'edit_unit_identifier': initial_unit_identifier,
            'page_title': f'Edit Sale #{sale.company_sale_id}',
            'page_subtitle': 'Update sale details',
        }
        if extra:
            ctx.update(extra)
        return ctx

    if request.method == 'POST':
        try:
            branch_id = request.POST.get('branch_id')
            customer_name = request.POST.get('customer_name', '').strip()
            customer_phone = request.POST.get('customer_phone', '').strip()
            customer_email = request.POST.get('customer_email', '').strip()
            customer_id_number = request.POST.get('customer_id_number', '').strip()
            next_of_keen_name = request.POST.get('next_of_keen_name', '').strip()
            next_of_keen_phone = request.POST.get('next_of_keen_phone', '').strip()
            payment_method = request.POST.get('payment_method', 'cash')
            payment_status = request.POST.get('payment_status', 'pending')
            selling_price_raw = request.POST.get('selling_price', 0)
            new_product_code = (request.POST.get('product_code') or '').strip()
            new_unit_identifier = (request.POST.get('unit_identifier') or '').strip()

            def _keep():
                return {
                    'edit_product_code': new_product_code or initial_product_code,
                    'edit_unit_identifier': new_unit_identifier or initial_unit_identifier,
                }

            if not branch_id:
                messages.error(request, 'Please select a branch.')
                return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))

            try:
                selling_price = float(selling_price_raw)
                if selling_price <= 0:
                    raise ValueError('non-positive')
            except (ValueError, TypeError):
                messages.error(request, 'Please enter a valid selling price.')
                return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))

            if not customer_name:
                messages.error(request, 'Customer name is required.')
                return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))

            branch = get_object_or_404(Branch, id=branch_id, company=company)

            from apps.epa_shop.services.sale_service import _resolve_product
            target_product = None
            target_kind = None
            if new_product_code:
                prod, kind, _ = _resolve_product(company, new_product_code)
                if not prod:
                    messages.error(
                        request,
                        f'Product code "{new_product_code}" was not found.'
                    )
                    return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))
                target_product = prod
                target_kind = kind

            target_unit = None
            if new_unit_identifier:
                target_unit = (
                    Unit.objects.select_related('smartphone', 'featurephone', 'electronic')
                    .filter(identifier=new_unit_identifier, status='available')
                    .first()
                )
                if not target_unit:
                    existing = (
                        Unit.objects.select_related('smartphone', 'featurephone', 'electronic')
                        .filter(identifier=new_unit_identifier)
                        .first()
                    )
                    if existing and any(it.unit_id == existing.id for it in sale_items):
                        target_unit = existing
                    else:
                        messages.error(
                            request,
                            f'Unit "{new_unit_identifier}" is not available.'
                        )
                        return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))

                if target_product:
                    unit_product_id = (
                        target_unit.smartphone_id
                        or target_unit.featurephone_id
                        or target_unit.electronic_id
                    )
                    if unit_product_id != target_product.id:
                        messages.error(
                            request,
                            f'Unit "{new_unit_identifier}" does not belong to '
                            f'product "{new_product_code}".'
                        )
                        return render(request, 'epa_shop/sale_form.html', _ctx(_keep()))

                if not target_product:
                    unit_prod = target_unit.smartphone or target_unit.featurephone or target_unit.electronic
                    if unit_prod:
                        target_product = unit_prod
                        if target_unit.smartphone_id:
                            target_kind = 'Smartphone'
                        elif target_unit.featurephone_id:
                            target_kind = 'FeaturePhone'
                        else:
                            target_kind = 'Electronic'

            sale.branch = branch
            sale.customer_name = customer_name
            sale.customer_phone = customer_phone
            sale.customer_email = customer_email
            sale.payment_method = payment_method
            sale.payment_status = payment_status
            sale.total_amount = Decimal(str(selling_price))
            sale.net_amount = Decimal(str(selling_price))
            sale.save()

            old_unit = sale_items[0].unit if sale_items and sale_items[0].unit else None

            if target_unit and old_unit and target_unit.id != old_unit.id:
                _restore_unit_stock(old_unit)

                target_unit.status = 'sold'
                target_unit.sold_date = timezone.now()
                target_unit.owner_name = customer_name
                target_unit.owner_phone = customer_phone
                target_unit.save(update_fields=[
                    'status', 'sold_date', 'owner_name', 'owner_phone',
                ])

                for item in sale_items:
                    if item.unit_id == old_unit.id:
                        item.unit = target_unit
                        item.save(update_fields=['unit'])

                if old_unit.smartphone_id:
                    _bump_product_stock(old_unit.smartphone, +1, branch=sale.branch)
                elif old_unit.featurephone_id:
                    _bump_product_stock(old_unit.featurephone, +1, branch=sale.branch)
                elif old_unit.electronic_id:
                    _bump_product_stock(old_unit.electronic, +1, branch=sale.branch)

                if target_unit.smartphone_id:
                    _bump_product_stock(target_unit.smartphone, -1, branch=sale.branch)
                elif target_unit.featurephone_id:
                    _bump_product_stock(target_unit.featurephone, -1, branch=sale.branch)
                elif target_unit.electronic_id:
                    _bump_product_stock(target_unit.electronic, -1, branch=sale.branch)

            elif target_unit and not old_unit:
                target_unit.status = 'sold'
                target_unit.sold_date = timezone.now()
                target_unit.owner_name = customer_name
                target_unit.owner_phone = customer_phone
                target_unit.save(update_fields=[
                    'status', 'sold_date', 'owner_name', 'owner_phone',
                ])

                for item in sale_items:
                    item.unit = target_unit
                    item.save(update_fields=['unit'])

                if target_unit.smartphone_id:
                    _bump_product_stock(target_unit.smartphone, -1, branch=sale.branch)
                elif target_unit.featurephone_id:
                    _bump_product_stock(target_unit.featurephone, -1, branch=sale.branch)
                elif target_unit.electronic_id:
                    _bump_product_stock(target_unit.electronic, -1, branch=sale.branch)

            if target_product:
                ct = ContentType.objects.get_for_model(target_product)
                for item in sale_items:
                    item.content_type = ct
                    item.object_id = target_product.id
                    item.item_name = target_product.display_name
                    item.item_sku = target_product.product_code
                    item.save(update_fields=[
                        'content_type', 'object_id', 'item_name', 'item_sku',
                    ])

            for item in sale_items:
                item.unit_price = Decimal(str(selling_price))
                item.total_price = Decimal(str(selling_price)) * item.quantity
                item.save(update_fields=['unit_price', 'total_price'])

            if sale.customer:
                _update_customer_fields(
                    sale.customer,
                    customer_name,
                    customer_phone,
                    customer_email,
                    customer_id_number=customer_id_number or None,
                    next_of_keen_name=next_of_keen_name or None,
                    next_of_keen_phone=next_of_keen_phone or None,
                )

            messages.success(request, f'Sale #{sale.company_sale_id} updated successfully!')
            return redirect(f'/epa_shop/sale/receipt/{sale.id}/')

        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, f'Error updating sale: {str(e)}')

    return render(request, 'epa_shop/sale_form.html', _ctx())


# ============================================
# SALE COMPLETE
# ============================================

@login_required
def sale_complete(request, sale_id=None, company_sale_id=None):
    """Mark a sale as completed — with payment method and amount tendered."""
    from decimal import Decimal, ROUND_HALF_UP

    sale_identifier = sale_id if sale_id is not None else company_sale_id

    if sale_identifier is None:
        raise Http404("No sale ID was supplied.")

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': 'No company assigned'}, status=400)

        messages.error(request, 'No company assigned.')
        return redirect('epa_shop:web-dashboard')

    sale = None

    if str(sale_identifier).isdigit():
        sale = Sale.objects.filter(
            id=int(sale_identifier), company=company
        ).first()

    if not sale:
        sale = Sale.objects.filter(
            company_sale_id=str(sale_identifier), company=company
        ).first()

    if not sale:
        raise Http404(f'Sale "{sale_identifier}" not found.')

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

    def verification_page():
        return render(request, 'epa_shop/sale_verify.html', {
            'sale': sale,
            'page_title': 'Verify Sale',
            'page_subtitle': f'Verify and complete sale #{sale.company_sale_id}',
        })

    if request.method == 'POST':
        try:
            payment_method = (request.POST.get('payment_method') or '').strip().lower()
            amount_tendered_raw = (request.POST.get('amount_tendered') or '').strip()
            payment_reference = (request.POST.get('payment_reference') or '').strip() or None
            pay_mode = (request.POST.get('pay_mode') or 'full').strip().lower()

            allowed_methods = {'cash', 'mpesa', 'card', 'bank_transfer'}

            if payment_method not in allowed_methods:
                messages.error(request, 'Please choose a valid payment method.')
                return verification_page()

            try:
                amount_tendered = Decimal(amount_tendered_raw)
                if not amount_tendered.is_finite():
                    raise ValueError
            except (ValueError, TypeError, ArithmeticError):
                messages.error(request, 'Invalid amount tendered.')
                return verification_page()

            if amount_tendered <= 0:
                messages.error(request, 'Amount tendered must be greater than zero.')
                return verification_page()

            if pay_mode == 'partial' and payment_method != 'cash':
                messages.error(request, 'Partial payments are only allowed for cash.')
                return verification_page()

            total = Decimal(str(sale.net_amount or 0))
            already_paid = Decimal(str(getattr(sale, 'paid_amount', 0) or 0))
            remaining = max(Decimal('0.00'), total - already_paid)

            if remaining <= Decimal('0.00') and sale.payment_status == 'paid':
                receipt_url = f'/epa_shop/sale/receipt/{sale.id}/'
                if (
                    request.headers.get('x-requested-with') == 'XMLHttpRequest'
                    or request.content_type == 'application/json'
                ):
                    return JsonResponse({
                        'success': True,
                        'message': f'Sale #{sale.company_sale_id} has already been completed.',
                        'sale_id': sale.id,
                        'redirect_url': receipt_url,
                    })
                messages.warning(
                    request,
                    f'Sale #{sale.company_sale_id} has already been completed.'
                )
                return redirect(receipt_url)

            if pay_mode == 'partial':
                if amount_tendered >= remaining:
                    messages.error(
                        request,
                        f'Amount tendered (KSh {amount_tendered}) fully covers the '
                        f'balance (KSh {remaining}). Switch to PAY FULL instead.'
                    )
                    return verification_page()
                new_paid = (already_paid + amount_tendered).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
                new_balance = (remaining - amount_tendered).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
                new_status = 'partially_paid'
            else:
                if payment_method == 'cash':
                    if amount_tendered < remaining:
                        messages.error(
                            request,
                            f'Amount tendered (KSh {amount_tendered}) is less than '
                            f'the remaining balance (KSh {remaining}). '
                            f'Switch to PAY PARTIAL if the customer is paying less.'
                        )
                        return verification_page()
                else:
                    if amount_tendered != remaining:
                        messages.error(
                            request,
                            f'For {payment_method.replace("_", " ").title()}, '
                            f'the amount must equal KSh {remaining}.'
                        )
                        return verification_page()
                new_paid = total
                new_balance = Decimal('0.00')
                new_status = 'paid'

            with transaction.atomic():
                locked_sale = Sale.objects.select_for_update().get(
                    id=sale.id, company=company
                )

                locked_sale.payment_status = new_status
                locked_sale.payment_method = payment_method
                locked_sale.paid_amount = new_paid
                locked_sale.balance_due = new_balance
                if hasattr(locked_sale, 'payment_reference'):
                    locked_sale.payment_reference = payment_reference
                locked_sale.save()

                if locked_sale.customer:
                    locked_sale.customer.save()

                if new_status == 'paid':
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

            receipt_url = f'/epa_shop/sale/receipt/{sale.id}/'

            if new_status == 'paid':
                success_message = (
                    f'Sale #{sale.company_sale_id} fully paid '
                    f'({payment_method.replace("_", " ").title()}).'
                )
            else:
                success_message = (
                    f'Partial payment recorded for #{sale.company_sale_id}. '
                    f'Paid now: KSh {amount_tendered:.2f}. '
                    f'Remaining balance: KSh {new_balance:.2f}.'
                )

            if (
                request.headers.get('x-requested-with') == 'XMLHttpRequest'
                or request.content_type == 'application/json'
            ):
                return JsonResponse({
                    'success': True,
                    'message': success_message,
                    'sale_id': sale.id,
                    'payment_status': new_status,
                    'paid_amount': float(new_paid),
                    'balance_due': float(new_balance),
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

    return verification_page()


# ============================================
# POS — PENDING PAYMENTS (POS tab)
# ============================================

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

    if request.user.role == 'company_cashier' and request.user.branch:
        qs = qs.filter(branch=request.user.branch)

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
        company=company, payment_status='pending'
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
# SALE DELETE — Pending Sale (admin only)
# ============================================

@login_required
@require_POST
def sale_delete_pending(request, pk):
    """Delete a PENDING sale — restores stock (Company Admin / Super Admin only)."""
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
            for item in sale.items.select_related('unit').all():
                if item.unit:
                    _restore_unit_stock(item.unit)

                _bump_product_stock(item.item, +item.quantity, branch=sale.branch)

            sale.items.all().delete()
            sale.delete()

        messages.success(request, f'Pending sale #{sale_label} deleted and stock restored.')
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
# REVERT PAID SALE → PENDING / PARTIALLY PAID
# ============================================

@login_required
@require_POST
def sale_revert_paid(request, pk):
    """Revert a paid sale back to pending (or partially_paid)."""
    from decimal import Decimal, ROUND_HALF_UP

    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    is_authorized = (
        is_viewing_company
        or getattr(request.user, 'is_company_admin', False)
        or getattr(request.user, 'is_super_admin', False)
        or getattr(request.user, 'is_superuser', False)
        or getattr(request.user, 'is_staff', False)
        or getattr(request.user, 'role', '') in ('company_admin', 'super_admin')
    )
    if not is_authorized:
        return JsonResponse(
            {'error': 'Only admins can revert a paid sale.'}, status=403
        )

    sale = Sale.objects.filter(id=pk, company=company).first()
    if not sale:
        return JsonResponse({'error': 'Sale not found.'}, status=404)

    if sale.payment_status not in ('paid', 'partially_paid'):
        return JsonResponse({
            'error': f"Only PAID or PARTIALLY PAID sales can be reverted. "
                    f"This sale is '{sale.payment_status}'."
        }, status=400)

    target_status = 'pending'
    keep_paid = Decimal('0.00')
    reason = ''

    try:
        if (request.content_type or '').startswith('application/json'):
            payload = json.loads(request.body or '{}')
            target_status = (payload.get('target_status') or 'pending').strip().lower()
            reason = (payload.get('reason') or '').strip()
            kp_raw = payload.get('keep_paid_amount')
        else:
            target_status = (request.POST.get('target_status') or 'pending').strip().lower()
            reason = (request.POST.get('reason') or '').strip()
            kp_raw = request.POST.get('keep_paid_amount')

        if target_status not in ('pending', 'partially_paid'):
            return JsonResponse(
                {'error': "target_status must be 'pending' or 'partially_paid'."},
                status=400,
            )

        if kp_raw not in (None, ''):
            keep_paid = Decimal(str(kp_raw))
            if keep_paid < 0:
                return JsonResponse({'error': 'keep_paid_amount cannot be negative.'}, status=400)
            if keep_paid > Decimal(str(sale.net_amount)):
                return JsonResponse(
                    {'error': 'keep_paid_amount cannot exceed the sale total.'},
                    status=400,
                )
    except (ValueError, TypeError, ArithmeticError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid payload.'}, status=400)

    total = Decimal(str(sale.net_amount or 0)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )

    if target_status == 'pending':
        keep_paid = Decimal('0.00')

    if keep_paid >= total:
        keep_paid = Decimal('0.00')
        target_status = 'pending'

    balance = (total - keep_paid).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    prev_status = sale.payment_status
    prev_paid = float(getattr(sale, 'paid_amount', 0) or 0)

    try:
        with transaction.atomic():
            sale.payment_status = target_status
            sale.paid_amount = keep_paid
            sale.balance_due = balance
            sale.save(update_fields=['payment_status', 'paid_amount', 'balance_due'])
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)

    msg = (
        f"Sale #{sale.company_sale_id} reverted to {target_status.upper()}."
        if target_status == 'pending'
        else (
            f"Sale #{sale.company_sale_id} reverted to PARTIALLY PAID — "
            f"paid KSh {keep_paid:.2f}, balance KSh {balance:.2f}."
        )
    )
    if reason:
        msg += f" Reason: {reason}"

    return JsonResponse({
        'success': True,
        'message': msg,
        'sale_id': sale.id,
        'sale_number': sale.company_sale_id,
        'previous_status': prev_status,
        'previous_paid_amount': prev_paid,
        'payment_status': target_status,
        'paid_amount': float(keep_paid),
        'balance_due': float(balance),
        'total': float(total),
    })


# ============================================
# SALE DELETE — Delete a Refunded Sale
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


# ============================================
# SALE RETURN — data endpoint (modal)
# ============================================

@login_required
def sale_return_data(request, sale_id):
    """Return a sale's items (with already-returned quantities) for the Return modal."""
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No company assigned.'}, status=400)

    sale = Sale.objects.filter(id=sale_id, company=company).first()
    if not sale:
        return JsonResponse({'success': False, 'error': 'Sale not found.'}, status=404)

    items_out = []
    for item in sale.items.all():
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


# ============================================
# SALE RETURN — process
# ============================================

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
                    raise SaleCreationError(f'Sale item {sale_item_id} not found on this sale.')
                if qty <= 0:
                    raise SaleCreationError('Return quantity must be greater than 0.')

                already_returned = ReturnItem.objects.filter(
                    sale_item=sale_item
                ).aggregate(s=Sum('quantity'))['s'] or 0
                remaining = sale_item.quantity - already_returned

                if qty > remaining:
                    raise SaleCreationError(
                        f'Cannot return {qty} of "{sale_item.item_name}" — '
                        f'only {remaining} remaining.'
                    )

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

                if sale_item.unit and (already_returned + qty >= sale_item.quantity):
                    _restore_unit_stock(sale_item.unit)

                product = sale_item.item
                if product:
                    previous_qty = product.total_quantity_in_stock
                    _bump_product_stock(product, +qty, branch=sale.branch)

                    record_stock_movement(
                        product=product,
                        movement_type='return',
                        quantity=qty,
                        previous_quantity=previous_qty,
                        new_quantity=product.total_quantity_in_stock,
                        branch=sale.branch,
                        unit=sale_item.unit,
                        reference_id=f"RETURN-{r.id}",
                        reference_model='ReturnItem',
                        notes=f'Return for Sale #{sale.company_sale_id} — {reason or "no reason"}',
                        performed_by=request.user,
                    )

                refund_total += sale_item.unit_price * qty

            all_fully_returned = True
            for item in sale.items.all():
                ret = ReturnItem.objects.filter(sale_item=item).aggregate(s=Sum('quantity'))['s'] or 0
                if ret < item.quantity:
                    all_fully_returned = False
                    break

            if all_fully_returned:
                sale.payment_status = 'refunded'
                sale.save(update_fields=['payment_status'])

            return JsonResponse({
                'success': True,
                'refund_total': float(refund_total),
                'refund_method': refund_method,
                'sale_fully_returned': all_fully_returned,
                'return_receipt_url': f'/epa_shop/sale/return-receipt/{created_returns[0].id}/',
            })

    except SaleCreationError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# SALE REVERSE — Restore stock + mark refunded
# ============================================

def _restore_sale_stock(sale, performed_by=None):
    """
    Restore stock for every line item on a reversed/refunded sale.
    """
    from apps.epa_shop.models import StockMovement
    restored_units = 0
    restored_accessory_qty = 0

    for item in sale.items.select_related('unit', 'content_type').all():
        product = item.item
        if product is None:
            continue

        branch = sale.branch
        if item.unit and getattr(item.unit, 'branch_id', None):
            branch = item.unit.branch

        if item.unit:
            unit = item.unit
            if unit.status != 'available':
                unit.status = 'available'
                unit.owner = None
                unit.owner_name = ''
                unit.owner_phone = ''
                unit.sold_date = None
                unit.save(update_fields=[
                    'status', 'owner', 'owner_name', 'owner_phone', 'sold_date',
                ])

                prev_total = product.total_quantity_in_stock or 0
                new_total = _bump_product_stock(product, +1, branch=branch)

                try:
                    record_stock_movement(
                        product=product,
                        movement_type='return',
                        quantity=+1,
                        previous_quantity=prev_total,
                        new_quantity=new_total,
                        branch=branch,
                        unit=unit,
                        reference_id=f"SALE-REVERSE-{sale.id}",
                        reference_model='Sale',
                        notes=f"Sale reversed - {sale.customer_name}",
                        performed_by=performed_by or sale.sold_by,
                    )
                except Exception:
                    import traceback
                    traceback.print_exc()

                restored_units += 1
        else:
            qty = int(item.quantity or 0)
            if qty > 0:
                prev_total = product.total_quantity_in_stock or 0
                new_total = _bump_product_stock(product, +qty, branch=branch)

                try:
                    record_stock_movement(
                        product=product,
                        movement_type='return',
                        quantity=+qty,
                        previous_quantity=prev_total,
                        new_quantity=new_total,
                        branch=branch,
                        unit=None,
                        reference_id=f"SALE-REVERSE-{sale.id}",
                        reference_model='Sale',
                        notes=f"Sale reversed - {sale.customer_name}",
                        performed_by=performed_by or sale.sold_by,
                    )
                except Exception:
                    import traceback
                    traceback.print_exc()

                restored_accessory_qty += qty

    return restored_units, restored_accessory_qty


@login_required
def sale_reverse(request, pk):
    """
    Reverse a sale:
      - Returns all units to available inventory
      - Re-adds accessory quantities to stock
      - Updates BranchStock + product total_quantity_in_stock
      - Marks sale as REFUNDED
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    sale = get_object_or_404(Sale, pk=pk, company=company)

    if sale.payment_status == 'refunded':
        messages.info(request, f'Sale #{sale.company_sale_id} is already refunded.')
        return redirect('/epa_shop/sales/')

    is_authorized = (
        is_viewing_company
        or request.user.is_company_admin
        or request.user.is_company_manager
        or request.user.is_super_admin
        or request.user.is_superuser
        or request.user.is_staff
    )
    if not is_authorized:
        messages.error(request, 'You do not have permission to reverse sales.')
        return redirect('/epa_shop/sales/')

    if request.method == 'POST':
        try:
            with transaction.atomic():
                restored_units, restored_qty = _restore_sale_stock(
                    sale, performed_by=request.user
                )

                sale.payment_status = 'refunded'
                sale.save(update_fields=['payment_status'])

                for item in sale.items.select_related('unit').all():
                    if item.unit and item.unit.owner:
                        owner = item.unit.owner
                        try:
                            owner.total_purchases = max(
                                Decimal('0.00'),
                                (owner.total_purchases or Decimal('0.00'))
                                - (item.total_price or Decimal('0.00')),
                            )
                            owner.purchase_count = max(
                                0, (owner.purchase_count or 0) - 1
                            )
                            owner.save(update_fields=[
                                'total_purchases', 'purchase_count',
                            ])
                        except Exception:
                            pass

            msg = f'Sale #{sale.company_sale_id} reversed.'
            if restored_units:
                msg += f' {restored_units} unit(s) returned to inventory.'
            if restored_qty:
                msg += f' {restored_qty} accessory quantity restored.'
            messages.success(request, msg)
        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, f'Error reversing sale: {e}')

        return redirect('/epa_shop/sales/')

    context = {
        'sale': sale,
        'page_title': 'Reverse Sale',
        'page_subtitle': f'Reverse sale #{sale.company_sale_id}',
    }
    return render(request, 'epa_shop/sale_reverse.html', context)