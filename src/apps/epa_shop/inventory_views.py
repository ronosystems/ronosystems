from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q
from .models import (
    Electronic, Smartphone, FeaturePhone, Accessory, StockMovement,
    Unit, StockTransfer,
)
from apps.companies.support_utils import (
    get_active_company,
    get_effective_branch,
)
from apps.companies.models import Branch
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from collections import Counter
import json
from django.contrib.contenttypes.models import ContentType
from .models import DiscontinuedProduct, BranchStock

User = get_user_model()


# ============================================
# LIVE STOCK HELPERS
# ============================================
def _available_smartphone_count(smartphone):
    return Unit.objects.filter(smartphone=smartphone, status='available').count()


def _available_featurephone_count(featurephone):
    return Unit.objects.filter(featurephone=featurephone, status='available').count()


def _available_electronic_count(electronic):
    return Unit.objects.filter(electronic=electronic, status='available').count()


def _available_unit_count(product, product_type):
    if product_type == 'Smartphone':
        return _available_smartphone_count(product)
    elif product_type == 'FeaturePhone':
        return _available_featurephone_count(product)
    elif product_type == 'Electronic':
        return _available_electronic_count(product)
    else:
        return product.total_quantity_in_stock  # Accessories use cache


def _live_stock_for(product, product_type):
    """Single dispatch point used by both inventory_list and the discontinue guard."""
    if product_type == 'Smartphone':
        return _available_smartphone_count(product)
    if product_type == 'FeaturePhone':
        return _available_featurephone_count(product)
    if product_type == 'Electronic':
        return _available_electronic_count(product)
    return product.total_quantity_in_stock


# ============================================
# THRESHOLDS
# ============================================
LOW_STOCK_THRESHOLD = 2
LOW_STOCK_MAX = 5
MEDIUM_STOCK_MAX = 19
GOOD_STOCK_MAX = 50


# ============================================
# INVENTORY LIST
# ============================================

@login_required
def inventory_list(request):
    """Main inventory page showing all products — using live Unit counts."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    show_discontinued = request.GET.get('show_discontinued') == '1'

    electronics_qs = Electronic.objects.filter(company=company)
    smartphones_qs = Smartphone.objects.filter(company=company)
    featurephones_qs = FeaturePhone.objects.filter(company=company)
    accessories_qs = Accessory.objects.filter(company=company)

    if not show_discontinued:
        electronics_qs = electronics_qs.filter(is_active=True)
        smartphones_qs = smartphones_qs.filter(is_active=True)
        featurephones_qs = featurephones_qs.filter(is_active=True)
        accessories_qs = accessories_qs.filter(is_active=True)

    branch_stock_map = {}
    for bs in BranchStock.objects.filter(company=company):
        key = (bs.content_type_id, bs.object_id)
        existing = branch_stock_map.get(key)
        if existing is None or bs.minimum_stock_level > existing:
            branch_stock_map[key] = int(bs.minimum_stock_level or LOW_STOCK_THRESHOLD)

    def _min_level_for(item):
        ct = ContentType.objects.get_for_model(item)
        return branch_stock_map.get(
            (ct.id, item.id), LOW_STOCK_THRESHOLD
        )

    electronics_data = []
    for e in electronics_qs:
        stock = _available_electronic_count(e)
        min_level = _min_level_for(e)
        electronics_data.append({
            'obj': e,
            'stock': stock,
            'units': Unit.objects.filter(electronic=e).count(),
            'min_level': min_level,
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
        })

    smartphones_data = []
    for p in smartphones_qs:
        stock = _available_smartphone_count(p)
        min_level = _min_level_for(p)
        smartphones_data.append({
            'obj': p,
            'stock': stock,
            'units': Unit.objects.filter(smartphone=p).count(),
            'min_level': min_level,
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
        })

    featurephones_data = []
    for p in featurephones_qs:
        stock = _available_featurephone_count(p)
        min_level = _min_level_for(p)
        featurephones_data.append({
            'obj': p,
            'stock': stock,
            'units': Unit.objects.filter(featurephone=p).count(),
            'min_level': min_level,
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
        })

    accessories_data = []
    for a in accessories_qs:
        stock = a.total_quantity_in_stock
        min_level = _min_level_for(a)
        accessories_data.append({
            'obj': a,
            'stock': stock,
            'units': stock,
            'min_level': min_level,
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
        })

    electronics_stock = sum(d['stock'] for d in electronics_data)
    smartphones_stock = sum(d['stock'] for d in smartphones_data)
    featurephones_stock = sum(d['stock'] for d in featurephones_data)
    phones_stock = smartphones_stock + featurephones_stock
    accessories_stock = sum(d['stock'] for d in accessories_data)

    electronics_count = len(electronics_data)
    smartphones_count = len(smartphones_data)
    featurephones_count = len(featurephones_data)
    phones_count = smartphones_count + featurephones_count
    accessories_count = len(accessories_data)

    electronics_unit_count = Unit.objects.filter(
        electronic__company=company, electronic__is_active=True,
        status='available',
    ).count()
    phones_unit_count = Unit.objects.filter(
        (Q(smartphone__company=company, smartphone__is_active=True) |
         Q(featurephone__company=company, featurephone__is_active=True)),
        status='available',
    ).count()
    accessories_unit_count = accessories_stock

    total_products = electronics_count + phones_count + accessories_count
    total_stock = electronics_stock + phones_stock + accessories_stock

    electronics_purchase_value = sum(d['obj'].purchase_price * d['stock'] for d in electronics_data)
    smartphones_purchase_value = sum(d['obj'].purchase_price * d['stock'] for d in smartphones_data)
    featurephones_purchase_value = sum(d['obj'].purchase_price * d['stock'] for d in featurephones_data)
    phones_purchase_value = smartphones_purchase_value + featurephones_purchase_value
    accessories_purchase_value = sum(d['obj'].purchase_price * d['stock'] for d in accessories_data)
    total_purchase_value = electronics_purchase_value + phones_purchase_value + accessories_purchase_value

    electronics_selling_value = sum(d['obj'].selling_price * d['stock'] for d in electronics_data)
    smartphones_selling_value = sum(d['obj'].selling_price * d['stock'] for d in smartphones_data)
    featurephones_selling_value = sum(d['obj'].selling_price * d['stock'] for d in featurephones_data)
    phones_selling_value = smartphones_selling_value + featurephones_selling_value
    accessories_selling_value = sum(d['obj'].selling_price * d['stock'] for d in accessories_data)
    total_selling_value = electronics_selling_value + phones_selling_value + accessories_selling_value

    expected_profit = total_selling_value - total_purchase_value
    expected_profit_margin = (
        (expected_profit / total_purchase_value * 100) if total_purchase_value > 0 else 0
    )

    electronics_best_value = sum(
        (d['obj'].best_price if d['obj'].best_price else d['obj'].selling_price) * d['stock']
        for d in electronics_data
    )
    smartphones_best_value = sum(
        (d['obj'].best_price if d['obj'].best_price else d['obj'].selling_price) * d['stock']
        for d in smartphones_data
    )
    featurephones_best_value = sum(
        (d['obj'].best_price if d['obj'].best_price else d['obj'].selling_price) * d['stock']
        for d in featurephones_data
    )
    phones_best_value = smartphones_best_value + featurephones_best_value
    accessories_best_value = sum(
        (d['obj'].best_price if d['obj'].best_price else d['obj'].selling_price) * d['stock']
        for d in accessories_data
    )
    total_best_value = electronics_best_value + phones_best_value + accessories_best_value
    best_price_profit = total_best_value - total_purchase_value

    low_stock_items = []

    def _append_low(item_obj, item_type, stock, min_level, model_str, specs_str):
        low_stock_items.append({
            'id': item_obj.id,
            'name': item_obj.display_name,
            'brand': item_obj.brand or '-',
            'model': model_str or '-',
            'specs': specs_str or '-',
            'type': item_type,
            'quantity': stock,
            'min_stock': min_level,
            'price': float(item_obj.selling_price or 0),
            'purchase_price': float(item_obj.purchase_price or 0),
            'product_code': item_obj.product_code or '-',
            'is_active': item_obj.is_active,
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
        })

    for d in electronics_data:
        if not d['obj'].is_active:
            continue
        if d['is_out_of_stock'] or d['is_low_stock']:
            _append_low(
                d['obj'], 'Electronic', d['stock'], d['min_level'],
                d['obj'].model_number,
                f"{d['obj'].ram} {d['obj'].storage}".strip(),
            )

    for d in smartphones_data:
        if not d['obj'].is_active:
            continue
        if d['is_out_of_stock'] or d['is_low_stock']:
            _append_low(
                d['obj'], 'Smartphone', d['stock'], d['min_level'],
                d['obj'].model,
                f"{d['obj'].ram} {d['obj'].storage_capacity}".strip(),
            )

    for d in featurephones_data:
        if not d['obj'].is_active:
            continue
        if d['is_out_of_stock'] or d['is_low_stock']:
            _append_low(
                d['obj'], 'Feature Phone', d['stock'], d['min_level'],
                d['obj'].model,
                f"{d['obj'].ram} {d['obj'].storage_capacity}".strip(),
            )

    for d in accessories_data:
        if not d['obj'].is_active:
            continue
        if d['is_out_of_stock'] or d['is_low_stock']:
            _append_low(
                d['obj'], 'Accessory', d['stock'], d['min_level'],
                d['obj'].model, d['obj'].accessory_type,
            )

    low_stock_items.sort(key=lambda x: (x['quantity'], (x['name'] or '').lower()))

    low_stock_out_count = sum(1 for i in low_stock_items if i['is_out_of_stock'])
    low_stock_low_count = sum(1 for i in low_stock_items if i['is_low_stock'])

    disc_qs = (
        DiscontinuedProduct.objects
        .filter(company=company)
        .select_related('content_type')
    )
    discontinued_count = disc_qs.count()
    disc_by_type = {}
    for ct in ContentType.objects.filter(
        app_label='epa_shop', model__in=['smartphone', 'featurephone', 'electronic', 'accessory']
    ):
        disc_by_type[ct.model] = disc_qs.filter(content_type=ct).count()

    eligible_to_discontinue = 0
    if not show_discontinued:
        for d in electronics_data:
            if d['obj'].is_active and d['stock'] == 0:
                eligible_to_discontinue += 1
        for d in smartphones_data:
            if d['obj'].is_active and d['stock'] == 0:
                eligible_to_discontinue += 1
        for d in featurephones_data:
            if d['obj'].is_active and d['stock'] == 0:
                eligible_to_discontinue += 1
        for d in accessories_data:
            if d['obj'].is_active and d['stock'] == 0:
                eligible_to_discontinue += 1

    context = {
        'company': company,
        'total_products': total_products,
        'total_stock': total_stock,
        'electronics_count': electronics_count,
        'phones_count': phones_count,
        'smartphones_count': smartphones_count,
        'featurephones_count': featurephones_count,
        'accessories_count': accessories_count,
        'low_stock_count': len(low_stock_items),
        'low_stock_out_count': low_stock_out_count,
        'low_stock_low_count': low_stock_low_count,
        'low_stock_items': low_stock_items[:10],
        'is_viewing_company': is_viewing_company,
        'electronics_unit_count': electronics_unit_count,
        'phones_unit_count': phones_unit_count,
        'accessories_unit_count': accessories_unit_count,
        'total_purchase_value': total_purchase_value,
        'total_selling_value': total_selling_value,
        'total_best_value': total_best_value,
        'expected_profit': expected_profit,
        'expected_profit_margin': expected_profit_margin,
        'best_price_profit': best_price_profit,
        'show_discontinued': show_discontinued,
        'discontinued_count': discontinued_count,
        'disc_by_type': disc_by_type,
        'eligible_to_discontinue': eligible_to_discontinue,
        'page_title': 'Inventory',
        'page_subtitle': 'Manage your stock',
    }
    return render(request, 'epa_shop/inventory.html', context)


# ============================================
# LOW STOCK
# ============================================

@login_required
def low_stock(request):
    """
    View all low stock items — live Unit counts, excluding discontinued.
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from .models import DiscontinuedProduct, BranchStock

    low_stock_items = []

    def _min_stock_for(item, default=LOW_STOCK_MAX):
        ct = ContentType.objects.get_for_model(item)
        bs = (
            BranchStock.objects
            .filter(company=company, content_type=ct, object_id=item.id)
            .order_by('-minimum_stock_level')
            .first()
        )
        if bs and bs.minimum_stock_level is not None:
            return int(bs.minimum_stock_level)
        return default

    def is_valid(item):
        if not getattr(item, 'is_active', True):
            return False
        ct = ContentType.objects.get_for_model(item)
        if DiscontinuedProduct.objects.filter(
            company=company, content_type=ct, object_id=item.id
        ).exists():
            return False
        return True

    def _build_row(item, item_type, live, model_str, specs_str):
        min_level = _min_stock_for(item)
        cutoff = max(min_level, GOOD_STOCK_MAX)
        if live > cutoff:
            return None
        return {
            'id': item.id,
            'product_code': item.product_code or '-',
            'name': item.display_name,
            'type': item_type,
            'brand': item.brand or '-',
            'model': model_str,
            'specs': specs_str,
            'quantity': live,
            'min_stock': min_level,
            'price': float(item.selling_price or 0),
            'purchase_price': float(item.purchase_price or 0),
            'sku': item.product_code or '-',
            'is_active': item.is_active,
            'is_out_of_stock': live <= 0,
            'is_low_stock': 0 < live <= min_level,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        }

    # ---------- 1. Electronics ----------
    for item in Electronic.objects.filter(company=company, is_active=True):
        if not is_valid(item):
            continue
        row = _build_row(
            item, 'Electronic',
            _available_electronic_count(item),
            item.model_number or '-',
            f"{item.ram} {item.storage}".strip() or '-',
        )
        if row:
            low_stock_items.append(row)

    # ---------- 2. Smartphones ----------
    for item in Smartphone.objects.filter(company=company, is_active=True):
        if not is_valid(item):
            continue
        row = _build_row(
            item, 'Smartphone',
            _available_smartphone_count(item),
            item.model or '-',
            f"{item.ram} {item.storage_capacity}".strip() or '-',
        )
        if row:
            low_stock_items.append(row)

    # ---------- 3. Feature Phones ----------
    for item in FeaturePhone.objects.filter(company=company, is_active=True):
        if not is_valid(item):
            continue
        row = _build_row(
            item, 'Feature Phone',
            _available_featurephone_count(item),
            item.model or '-',
            f"{item.ram} {item.storage_capacity}".strip() or '-',
        )
        if row:
            low_stock_items.append(row)

    # ---------- 4. Accessories ----------
    for item in Accessory.objects.filter(company=company, is_active=True):
        if not is_valid(item):
            continue
        row = _build_row(
            item, 'Accessory',
            item.total_quantity_in_stock,
            item.model or '-',
            item.accessory_type or '-',
        )
        if row:
            low_stock_items.append(row)

    low_stock_items.sort(key=lambda x: (x['quantity'], (x['name'] or '').lower()))

    search_query = request.GET.get('search', '')
    if search_query:
        s = search_query.lower()
        low_stock_items = [
            i for i in low_stock_items
            if s in i['name'].lower()
            or s in i['brand'].lower()
            or s in i['model'].lower()
            or s in i['product_code'].lower()
        ]

    category_filter = request.GET.get('category', '')
    if category_filter:
        low_stock_items = [i for i in low_stock_items if i['type'] == category_filter]

    stock_filter = request.GET.get('stock', '')
    if stock_filter == 'critical':
        low_stock_items = [i for i in low_stock_items if i['quantity'] <= 0]
    elif stock_filter == 'low':
        low_stock_items = [
            i for i in low_stock_items
            if 0 < i['quantity'] <= LOW_STOCK_MAX
        ]
    elif stock_filter == 'medium':
        low_stock_items = [
            i for i in low_stock_items
            if LOW_STOCK_MAX < i['quantity'] <= MEDIUM_STOCK_MAX
        ]
    elif stock_filter == 'good':
        low_stock_items = [
            i for i in low_stock_items
            if i['quantity'] > MEDIUM_STOCK_MAX
        ]

    per_page_raw = request.GET.get('per_page', '10')
    per_page = per_page_raw if per_page_raw == 'all' else int(per_page_raw or 10)

    if per_page == 'all':
        page_obj = None
    else:
        paginator = Paginator(low_stock_items, per_page)
        page = request.GET.get('page', 1)
        try:
            page_obj = paginator.page(page)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

    context = {
        'company': company,
        'page_obj': page_obj,
        'total_count': len(low_stock_items),
        'low_stock_count': len(low_stock_items),
        'search_query': search_query,
        'category_filter': category_filter,
        'stock_filter': stock_filter,
        'per_page': per_page if per_page != 'all' else 10,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Low Stock Items',
        'page_subtitle': 'Items that need restocking',
        'low_stock_max': LOW_STOCK_MAX,
        'medium_stock_max': MEDIUM_STOCK_MAX,
        'good_stock_max': GOOD_STOCK_MAX,
        'all_low_stock_json': json.dumps(low_stock_items, default=str),
    }
    return render(request, 'epa_shop/low_stock.html', context)


# ============================================
# STOCK MOVEMENT
# ============================================
@login_required
def stock_movement(request):
    """View stock movement history — unchanged."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.db.models import Q

    movements = StockMovement.objects.filter(company=company).prefetch_related(
        'product'
    ).select_related('performed_by').order_by('-created_at')

    movement_type = request.GET.get('type', '')
    if movement_type:
        movements = movements.filter(movement_type=movement_type)

    search_query = request.GET.get('search', '').strip()
    if search_query:
        movements = movements.filter(
            Q(notes__icontains=search_query) |
            Q(reference_id__icontains=search_query)
        )

        all_movements = StockMovement.objects.filter(
            company=company
        ).select_related('performed_by', 'content_type').order_by('-created_at')
        if movement_type:
            all_movements = all_movements.filter(movement_type=movement_type)

        movement_list = [
            m for m in all_movements
            if (search_query.lower() in (m.notes or '').lower()
                or search_query.lower() in (m.reference_id or '').lower()
                or (m.content_object and search_query.lower() in m.content_object.name.lower()))
        ]

        try:
            per_page = int(request.GET.get('per_page', 20))
        except (ValueError, TypeError):
            per_page = 20

        paginator = Paginator(movement_list, per_page)
        page = request.GET.get('page', 1)

        try:
            page_obj = paginator.page(page)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)
    else:
        try:
            per_page = int(request.GET.get('per_page', 20))
        except (ValueError, TypeError):
            per_page = 20

        paginator = Paginator(movements, per_page)
        page = request.GET.get('page', 1)

        try:
            page_obj = paginator.page(page)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

    context = {
        'company': company,
        'page_obj': page_obj,
        'movements': page_obj.object_list,
        'total_count': paginator.count,
        'search_query': search_query,
        'movement_type': movement_type,
        'per_page': per_page,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Stock Movements',
        'page_subtitle': 'Inventory transaction history',
    }
    return render(request, 'epa_shop/stock_movement.html', context)


# ============================================
# BULK UNIT TRANSFER
# ============================================
@login_required
def bulk_transfer(request):
    from apps.epa_shop.product_views import get_or_create_owner_from_user

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_authorized = (
        is_viewing_company or
        request.user.role in ('super_admin', 'company_admin', 'company_manager', 'stock_controller')
    )
    if not is_authorized:
        messages.error(request, 'You do not have permission to perform bulk transfers.')
        return redirect('/epa_shop/inventory/')

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    users = (
        User.objects
        .filter(
            Q(company=company) | Q(memberships__company=company, memberships__is_active=True),
            is_active=True
        )
        .exclude(role__in=['super_admin', 'company_admin', 'company_manager'])
        .distinct()
        .order_by('first_name', 'last_name', 'username')
    )

    pending_transfers = StockTransfer.objects.filter(
        company=company,
        status='in_transit'
    ).select_related('from_branch', 'to_branch').order_by('-created_at')

    summary = None

    if request.method == 'POST':
        transfer_type = request.POST.get('transfer_type', 'branch')
        from_mode = request.POST.get('from_mode', 'specific')

        from_branch_id = request.POST.get('from_branch', '').strip()
        to_branch_id = request.POST.get('to_branch', '').strip()
        from_user_id = request.POST.get('from_user', '').strip()
        to_user_id = request.POST.get('to_user', '').strip()

        raw = request.POST.get('identifiers', '')
        identifiers = [
            line.strip() for line in raw.replace(',', '\n').splitlines() if line.strip()
        ]
        seen = set()
        identifiers = [x for x in identifiers if not (x in seen or seen.add(x))]

        errors = []
        if not identifiers:
            errors.append('Please enter at least one IMEI / Serial number.')

        if transfer_type == 'branch':
            if not to_branch_id:
                errors.append('"To Branch" is required.')
            if from_mode == 'specific' and not from_branch_id:
                errors.append('"From Branch" is required when using a specific source.')
            if from_mode == 'specific' and from_branch_id == to_branch_id:
                errors.append('Source and destination branches must be different.')
        elif transfer_type == 'user':
            if not to_user_id:
                errors.append('"To User" is required.')
            if from_mode == 'specific' and not from_user_id:
                errors.append('"From User" is required when using a specific source.')
            if from_mode == 'specific' and from_user_id == to_user_id:
                errors.append('Source and destination users must be different.')
        else:
            errors.append('Invalid transfer type.')

        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            from_branch = to_branch = None
            from_user = to_user = None
            to_owner = None

            if transfer_type == 'branch':
                to_branch = Branch.objects.filter(id=to_branch_id, company=company).first()
                if not to_branch:
                    messages.error(request, 'Invalid destination branch.')
                    return redirect('epa_shop:bulk-transfer')

                if from_mode == 'specific':
                    from_branch = Branch.objects.filter(id=from_branch_id, company=company).first()
                    if not from_branch:
                        messages.error(request, 'Invalid source branch.')
                        return redirect('epa_shop:bulk-transfer')
            else:
                to_user = User.objects.filter(
                    Q(id=to_user_id, company=company) |
                    Q(id=to_user_id, memberships__company=company, memberships__is_active=True)
                ).distinct().first()

                if not to_user:
                    messages.error(request, 'Invalid destination user.')
                    return redirect('epa_shop:bulk-transfer')

                if from_mode == 'specific':
                    from_user = User.objects.filter(
                        Q(id=from_user_id, company=company) |
                        Q(id=from_user_id, memberships__company=company, memberships__is_active=True)
                    ).distinct().first()

                    if not from_user:
                        messages.error(request, 'Invalid source user.')
                        return redirect('epa_shop:bulk-transfer')

                to_owner = get_or_create_owner_from_user(to_user, company=company)

            moved = []
            skipped = []
            not_found = []

            with transaction.atomic():
                for ident in identifiers:
                    unit = (
                        Unit.objects
                        .filter(identifier=ident)
                        .select_related('smartphone', 'featurephone', 'electronic', 'owner')
                        .first()
                    )

                    if not unit:
                        not_found.append(ident)
                        continue

                    product = unit.smartphone or unit.featurephone or unit.electronic
                    if not product or product.company_id != company.id:
                        skipped.append((ident, 'Belongs to a different company'))
                        continue

                    if unit.status == 'sold':
                        skipped.append((ident, 'Unit is Already SOLD and cannot be transferred'))
                        continue

                    if transfer_type == 'branch':
                        current_branch = unit.branch
                        if from_mode == 'specific' and current_branch:
                            if current_branch.id != from_branch.id:
                                skipped.append((ident, f'Currently in "{current_branch.name}", not "{from_branch.name}"'))
                                continue

                        unit.branch = to_branch
                        unit.save(update_fields=['branch', 'updated_at'])

                        moved.append({
                            'identifier': ident,
                            'from': current_branch.name if current_branch else '-',
                            'to': to_branch.name,
                        })
                    else:
                        current_owner_name = ''
                        current_phone = ''
                        if unit.owner:
                            current_owner_name = unit.owner.name
                            current_phone = (unit.owner.phone or '').strip()
                        elif unit.owner_name:
                            current_owner_name = unit.owner_name
                            current_phone = (unit.owner_phone or '').strip()

                        if from_mode == 'specific' and from_user:
                            expected_phone = (from_user.phone or '').strip()

                            if expected_phone:
                                if current_phone != expected_phone:
                                    skipped.append((ident, f'Assigned to "{current_owner_name or "nobody"}", not "{from_user.get_full_name() or from_user.username}"'))
                                    continue
                            else:
                                expected_name = (from_user.get_full_name() or from_user.username).strip().lower()
                                actual_name = (current_owner_name or '').strip().lower()
                                if actual_name != expected_name:
                                    skipped.append((ident, f'Assigned to "{current_owner_name or "nobody"}", not "{from_user.get_full_name() or from_user.username}"'))
                                    continue

                        unit.owner = to_owner
                        unit.owner_name = to_owner.name if to_owner else ''
                        unit.owner_phone = to_owner.phone if to_owner else ''
                        unit.save(update_fields=['owner', 'owner_name', 'owner_phone', 'updated_at'])

                        moved.append({
                            'identifier': ident,
                            'from': current_owner_name or 'unassigned',
                            'to': to_owner.name if to_owner else '-',
                        })

            summary = {
                'transfer_type': transfer_type,
                'from_mode': from_mode,
                'from_label': (
                    (from_branch.name if from_branch else 'Anywhere')
                    if transfer_type == 'branch'
                    else (from_user.get_full_name() or from_user.username if from_user else 'Anywhere')
                ),
                'to_label': (
                    to_branch.name if transfer_type == 'branch'
                    else (to_user.get_full_name() or to_user.username)
                ),
                'moved': moved,
                'skipped': skipped,
                'not_found': not_found,
                'total': len(identifiers),
            }

            if moved:
                messages.success(request, f'Successfully transferred {len(moved)} of {len(identifiers)} unit(s).')
            if skipped or not_found:
                messages.warning(request, f'{len(skipped)} skipped, {len(not_found)} not found.')

    context = {
        'company': company,
        'branches': branches,
        'users': users,
        'summary': summary,
        'pending_transfers': pending_transfers,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Bulk Unit Transfer',
        'page_subtitle': 'Move many IMEI / Serial units at once',
    }
    return render(request, 'epa_shop/bulk_transfer.html', context)


# ============================================
# BULK TRANSFER — STOCK CHECK (AJAX)
# ============================================

@login_required
@require_POST
def bulk_transfer_check(request):
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company'}, status=400)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    identifiers = payload.get('identifiers', []) or []
    counts = Counter(identifiers)
    seen_in_results = set()

    results = []
    for ident in identifiers:
        if counts[ident] > 1 and ident in seen_in_results:
            results.append({
                'identifier': ident, 'status': 'duplicate',
                'product_code': '', 'product_name': '', 'branch': '', 'owner': '',
            })
            continue

        unit = (
            Unit.objects
            .filter(identifier=ident)
            .select_related('smartphone', 'featurephone', 'electronic', 'branch', 'owner')
            .first()
        )

        if not unit:
            results.append({
                'identifier': ident, 'status': 'not_found',
                'product_code': '', 'product_name': '', 'branch': '', 'owner': '',
            })
            seen_in_results.add(ident)
            continue

        product = unit.smartphone or unit.featurephone or unit.electronic
        if not product:
            results.append({
                'identifier': ident, 'status': 'not_found',
                'product_code': '', 'product_name': '', 'branch': '', 'owner': '',
            })
            seen_in_results.add(ident)
            continue

        if product.company_id != company.id:
            results.append({
                'identifier': ident, 'status': 'another_company',
                'product_code': product.product_code or '',
                'product_name': getattr(product, 'name', '') or '',
                'branch': '', 'owner': '',
            })
            seen_in_results.add(ident)
            continue

        if unit.status == 'sold':
            results.append({
                'identifier': ident, 'status': 'sold',
                'product_code': product.product_code or '',
                'product_name': getattr(product, 'name', '') or '',
                'branch': unit.branch.name if unit.branch else '',
                'owner': unit.owner.name if unit.owner else (unit.owner_name or ''),
            })
            seen_in_results.add(ident)
            continue

        owner_label = ''
        if unit.owner:
            owner_label = unit.owner.name
        elif unit.owner_name:
            owner_label = unit.owner_name

        results.append({
            'identifier': ident, 'status': 'found',
            'product_code': product.product_code or '',
            'product_name': getattr(product, 'name', '') or '',
            'branch': unit.branch.name if unit.branch else '',
            'owner': owner_label,
        })
        seen_in_results.add(ident)

    return JsonResponse({'results': results})


# ============================================
# RECEIVE TRANSFER
# ============================================

@login_required
def receive_transfer_view(request, transfer_id):
    from apps.epa_shop.services.stock import receive_transfer

    company, _ = get_active_company(request)
    transfer = get_object_or_404(StockTransfer, id=transfer_id, company=company)

    is_super_admin = request.user.role == 'super_admin' or request.user.is_superuser
    user_branch = get_effective_branch(request)

    if not is_super_admin and user_branch:
        if transfer.to_branch != user_branch:
            messages.error(request, "You can only receive transfers destined for your branch.")
            return redirect('epa_shop:bulk-transfer')

    try:
        receive_transfer(transfer, request.user)
        messages.success(request, f"Successfully received {transfer.quantity} units of {transfer.product.name}.")
    except Exception as e:
        messages.error(request, str(e))

    return redirect('epa_shop:bulk-transfer')


# ============================================
# DISCONTINUED PRODUCTS
# ============================================

@login_required
def discontinue_product_view(request, product_code):
    from .services.stock import discontinue_product

    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.error(request, 'No active company.')
        return redirect('epa_shop:epa-inventory')

    if not (is_viewing_company or request.user.role in (
        'super_admin', 'company_admin', 'company_manager', 'stock_controller'
    )):
        messages.error(request, 'You do not have permission to discontinue products.')
        return redirect('epa_shop:epa-inventory')

    if request.method != 'POST':
        return redirect('epa_shop:epa-inventory')

    product = None
    for model in (Smartphone, FeaturePhone, Electronic, Accessory):
        product = model.objects.filter(
            company=company, product_code=product_code
        ).first()
        if product:
            break

    if not product:
        messages.error(request, f'No product found with code "{product_code}".')
        return redirect('epa_shop:epa-inventory')

    reason    = request.POST.get('reason', 'end_of_life')
    notes     = request.POST.get('notes', '').strip()
    repl_code = request.POST.get('replacement_product_code', '').strip()

    try:
        record = discontinue_product(
            product, request.user,
            reason=reason,
            notes=notes,
            replacement_code=repl_code,
        )
        msg = (
            f'"{product.name}" ({product.product_code}) marked as discontinued '
            f'({record.get_reason_display()}).'
        )
        if record.replacement_product_code:
            msg += f' Replacement: {record.replacement_product_name} '
            msg += f'({record.replacement_product_code}).'
        messages.success(request, msg)
    except ValueError as e:
        messages.error(request, str(e))
    except Exception as e:
        messages.error(request, f'Could not discontinue: {e}')

    return redirect('epa_shop:epa-inventory')


@login_required
def discontinued_products_list(request):
    """List all discontinued products for this company."""
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    qs = (
        DiscontinuedProduct.objects
        .filter(company=company)
        .select_related('content_type', 'discontinued_by')
        .order_by('-discontinued_at')
    )

    search_query = request.GET.get('search', '').strip()
    if search_query:
        qs = qs.filter(
            Q(product_name__icontains=search_query) |
            Q(product_code__icontains=search_query) |
            Q(notes__icontains=search_query)
        )

    reason_filter = request.GET.get('reason', '')
    if reason_filter:
        qs = qs.filter(reason=reason_filter)

    try:
        per_page = int(request.GET.get('per_page', 20))
    except (ValueError, TypeError):
        per_page = 20

    paginator = Paginator(qs, per_page)
    page = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        'company': company,
        'page_obj': page_obj,
        'total_count': paginator.count,
        'search_query': search_query,
        'reason_filter': reason_filter,
        'reason_choices': DiscontinuedProduct.REASON_CHOICES,
        'per_page': per_page,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Discontinued Products',
        'page_subtitle': 'Products no longer stocked',
    }
    return render(request, 'epa_shop/discontinued_products.html', context)


@login_required
@require_POST
def set_replacement_view(request, record_id):
    """Set, change, or clear the replacement product on a DiscontinuedProduct."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.error(request, 'No active company.')
        return redirect('epa_shop:discontinued-products')

    if not (is_viewing_company or request.user.role in (
        'super_admin', 'company_admin', 'company_manager', 'stock_controller'
    )):
        messages.error(request, 'You do not have permission to edit discontinued products.')
        return redirect('epa_shop:discontinued-products')

    record = get_object_or_404(
        DiscontinuedProduct, pk=record_id, company=company,
    )

    code = request.POST.get('replacement_product_code', '').strip()

    if not code:
        record.set_replacement(None)
        messages.success(request, f'Replacement cleared for "{record.product_name}".')
        return redirect('epa_shop:discontinued-products')

    replacement = None
    for model in (Smartphone, FeaturePhone, Electronic, Accessory):
        replacement = model.objects.filter(
            company=company, product_code=code,
        ).first()
        if replacement:
            break

    if not replacement:
        messages.error(request, f'No active product found with code "{code}".')
        return redirect('epa_shop:discontinued-products')

    if (replacement.pk == record.object_id
            and ContentType.objects.get_for_model(replacement) == record.content_type):
        messages.error(request, 'A product cannot be its own replacement.')
        return redirect('epa_shop:discontinued-products')

    record.set_replacement(replacement)
    messages.success(
        request,
        f'Replacement for "{record.product_name}" set to '
        f'{replacement.name} ({replacement.product_code}).'
    )
    return redirect('epa_shop:discontinued-products')


@login_required
def reactivate_product_view(request, product_code):
    """POST: undo a discontinuation."""
    from .services.stock import reactivate_product

    company, is_viewing_company = get_active_company(request)
    if not company:
        return redirect('epa_shop:epa-inventory')

    if request.method != 'POST':
        return redirect('epa_shop:discontinued-products')

    product = None
    for model in (Smartphone, FeaturePhone, Electronic, Accessory):
        product = model.objects.filter(company=company, product_code=product_code).first()
        if product:
            break

    if not product:
        messages.error(request, f'No product found with code "{product_code}".')
        return redirect('epa_shop:discontinued-products')

    reactivate_product(product, request.user)
    messages.success(request, f'"{product.name}" is active again.')
    return redirect('epa_shop:discontinued-products')