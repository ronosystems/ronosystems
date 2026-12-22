import json
from decimal import Decimal, ROUND_HALF_UP

from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from apps.companies.models import Branch, Company
from .models import Smartphone, FeaturePhone, Electronic, Accessory, Unit, Sale
from django.utils import timezone
from django.db.models import Sum, Q
from django.http import JsonResponse
from django.contrib.auth import authenticate, get_user_model
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET
from apps.accounts.models import Membership
from apps.companies.support_utils import get_active_company
from apps.companies.settings_views import get_company_settings
from apps.customers.models import Customer
from django.db import transaction


# ============================================
# TAX HELPER — reads Payment Settings
# ============================================
def get_pos_tax_config(company):
    try:
        company_settings = get_company_settings(company)
        payment = company_settings.get('payment', {})
        enable_tax = bool(payment.get('enable_tax', False))
        try:
            tax_rate = float(payment.get('default_tax_rate', 0) or 0)
        except (ValueError, TypeError):
            tax_rate = 0.0
        return enable_tax, tax_rate
    except Exception:
        return False, 0.0


# ============================================
# OWNER / SUPERUSER HELPERS
# ============================================
def _is_owner_user(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return bool(getattr(user, 'is_superuser', False) or getattr(user, 'role', '') == 'super_admin')


def _make_cashier_dict(membership, company, override_role=None):
    return {
        'id': membership.user_id,
        'name': membership.user.full_name or membership.user.username,
        'role': override_role or membership.role,
        'branch_id': membership.branch_id,
        'branch_name': membership.branch.name if membership.branch else None,
        'company_id': company.id,
        'company_name': company.name,
        'membership_id': membership.id,
        'is_owner': bool(membership.user and membership.user.is_owner),
    }


def _owner_membership_for(company, request_user=None):
    if _is_owner_user(request_user):
        membership = Membership.objects.select_related('user', 'company', 'branch').filter(
            company=company, user=request_user, is_active=True
        ).first()
        if not membership:
            return {
                'id': request_user.id,
                'name': request_user.full_name or request_user.username,
                'role': 'super_admin',
                'branch_id': None,
                'branch_name': None,
                'company_id': company.id,
                'company_name': company.name,
                'membership_id': None,
                'is_owner': True,
            }, None
        return _make_cashier_dict(membership, company, override_role='super_admin'), membership

    membership = Membership.find_owner_membership(company)
    if membership:
        return _make_cashier_dict(membership, company, override_role='super_admin'), membership

    return None, None


# ============================================
# CASHIER SESSION HELPERS
# ============================================
def _current_cashier(request):
    return request.session.get('pos_cashier')


def _require_cashier(request):
    cashier = _current_cashier(request)
    if not cashier:
        return None, JsonResponse(
            {'error': 'Not unlocked. Please enter your PIN.', 'locked': True},
            status=401,
        )
    return cashier, None


def _pos_scope(request):
    cashier, err = _require_cashier(request)
    if err:
        return None, None, None, err
    company = Company.objects.filter(id=cashier['company_id'], is_active=True).first()
    if not company:
        return None, None, None, JsonResponse(
            {'error': 'Company not found', 'locked': True}, status=401)
    return company, cashier, cashier['branch_id'], None


def _page_scope(request):
    company, is_viewing_company = get_active_company(request)
    if not company:
        if _is_owner_user(request.user):
            messages.info(request, 'Please select a company to view.')
            return None, None, False, redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return None, None, False, redirect('/dashboard/')
    if is_viewing_company:
        return company, None, True, None
    if getattr(request.user, 'role', None) == 'company_cashier' and not _is_owner_user(request.user):
        if not getattr(request.user, 'branch', None):
            messages.warning(request, 'You are not assigned to any branch. Please contact admin.')
            return None, None, False, redirect('/dashboard/')
        return company, request.user.branch.id, False, None
    branch_id = getattr(getattr(request.user, 'branch', None), 'id', None)
    return company, branch_id, False, None


# ============================================
# PRELOAD CASHIERS
# ============================================
@require_GET
def pos_preload_cashiers(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Login required'}, status=401)
    if not _is_owner_user(request.user) and getattr(request.user, 'role', '') not in [
        'company_admin', 'company_manager', 'company_owner', 'super_admin'
    ]:
        return JsonResponse({'error': 'Only manager can preload'}, status=403)

    company, _, _, err = _page_scope(request)
    if err:
        return JsonResponse({'error': 'No company'}, status=400)

    cashiers = []
    for m in Membership.objects.filter(company=company, is_active=True).select_related('user', 'branch'):
        is_owner = bool(m.user and m.user.is_owner)
        if not m.pos_pin_lookup and not is_owner:
            continue
        cashiers.append({
            'user_id': m.user_id,
            'name': m.user.full_name or m.user.username,
            'role': 'super_admin' if is_owner else m.role,
            'branch_id': m.branch_id,
            'branch_name': m.branch.name if m.branch else None,
            'company_id': company.id,
            'pin_hash': m.pos_pin,
            'is_owner': is_owner,
        })
    return JsonResponse({'cashiers': cashiers})


# ============================================
# PIN LOGIN (with owner bypass)
# ============================================
@require_POST
@csrf_exempt
def pos_cashier_login(request):
    try:
        data = json.loads(request.body)
        company, _ = get_active_company(request)
        if not company:
            company_id = data.get('company_id')
            if company_id:
                company = Company.objects.filter(id=company_id, is_active=True).first()
        if not company:
            return JsonResponse(
                {'success': False, 'error': 'Company could not be resolved from this domain.'},
                status=400,
            )

        raw_pin = (data.get('pin') or '').strip().upper()
        digits = ''.join(ch for ch in raw_pin if ch.isdigit())

        membership = None
        cashier = None

        if len(digits) == 4:
            membership = Membership.find_by_pin(company, digits)
            if membership and membership.check_pos_pin(digits):
                cashier = _make_cashier_dict(membership, company)
            else:
                for m in Membership.objects.select_related('user', 'branch').filter(
                    company=company, is_active=True
                ):
                    if m.user and m.user.is_owner and m.check_pos_pin(digits):
                        membership = m
                        cashier = _make_cashier_dict(m, company, override_role='super_admin')
                        break

        if not cashier:
            owner_cashier, owner_membership = _owner_membership_for(company, request.user)
            if owner_cashier:
                cashier = owner_cashier
                membership = owner_membership

        if not cashier:
            if len(digits) != 4:
                return JsonResponse({'success': False, 'error': 'PIN must be 4 digits.'}, status=400)
            return JsonResponse({'success': False, 'error': 'Invalid PIN for this company.'}, status=401)

        request.session['pos_cashier'] = cashier
        request.session['pos_company_id'] = company.id
        request.session.modified = True
        request.session.set_expiry(60 * 60 * 24 * 30)
        request.session.save()

        response = JsonResponse({'success': True, 'cashier': cashier})
        response['Cache-Control'] = 'no-store'
        return response

    except Exception as e:
        import traceback; print(traceback.format_exc())
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@require_POST
def pos_cashier_lock(request):
    request.session.pop('pos_cashier', None)
    request.session.pop('pos_company_id', None)
    request.session.modified = True
    request.session.save()
    return JsonResponse({'success': True})



# ============================================
# GLOBAL UNIT SEARCH (for top-navbar modal)
# ============================================

@login_required
def global_unit_search(request):
    """
    Global unit search — used by the top-navbar search modal.

    - Searches ALL Unit rows for the active company, ANY status
      (available, sold, reserved, repair) — needed for the "View Receipt"
      action on sold units.
    - Matches by identifier / owner name / owner phone.
    - No POS scope / cashier check — any authenticated user can call it.
    - Returns {results: [...]} matching the modal JS expectations.
    """
    from apps.companies.support_utils import get_active_company
    from apps.epa_shop.models import SaleItem
    from django.db.models import Q

    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'results': []})

    q = (request.GET.get('q') or '').strip()

    qs = (
        Unit.objects
        .filter(company=company)
        .select_related('smartphone', 'featurephone', 'electronic', 'branch', 'owner')
        .order_by('-created_at')
    )

    if q:
        qs = qs.filter(
            Q(identifier__icontains=q)
            | Q(owner_name__icontains=q)
            | Q(owner_phone__icontains=q)
        )

    qs = qs[:100]

    results = []
    for u in qs:
        product = u.smartphone or u.featurephone or u.electronic
        product_kind = (
            'smartphone' if u.smartphone_id
            else 'featurephone' if u.featurephone_id
            else 'electronic' if u.electronic_id
            else None
        )

        sale_item = (
            SaleItem.objects
            .filter(unit=u)
            .select_related('sale')
            .order_by('-created_at')
            .first()
        )
        sale = sale_item.sale if sale_item else None

        results.append({
            'id': u.id,
            'identifier': u.identifier,
            'unit_type': u.unit_type,
            'status': u.status,
            'owner_name': u.owner_name or (u.owner.name if u.owner else ''),
            'owner_phone': u.owner_phone or (u.owner.phone if u.owner else ''),
            'sale': (
                {
                    'id': sale.id,
                    'company_sale_id': sale.company_sale_id,
                    'sale_date': sale.sale_date.isoformat() if sale.sale_date else None,
                    'net_amount': float(sale.net_amount or 0),
                }
                if sale else None
            ),
            'product': (
                {
                    'id': product.id,
                    'product_code': product.product_code,
                    'name': product.display_name,
                    'kind': product_kind,
                }
                if product else None
            ),
        })

    return JsonResponse({'results': results})




# ============================================
# DASHBOARD
# ============================================
@require_GET
def pos_dashboard(request):
    company, branch_id, is_viewing_company, err = _page_scope(request)
    if err:
        return err
    if branch_id:
        branches = Branch.objects.filter(company=company, is_active=True, id=branch_id)
        user_branch = branches.first()
    else:
        branches = Branch.objects.filter(company=company, is_active=True)
        user_branch = None
    enable_tax, tax_rate = get_pos_tax_config(company)
    company_settings = get_company_settings(company)
    receipt_settings = company_settings.get('receipt', {})
    require_pos_pin = company_settings.get('payment', {}).get('require_pos_pin', False)

    pos_cashier = _current_cashier(request)
    effective_role = (pos_cashier or {}).get('role') or request.user.role

    is_owner = _is_owner_user(request.user) or (pos_cashier or {}).get('is_owner', False)

    can_view_dashboard = (
        is_owner
        or effective_role in (
            'company_admin', 'company_manager', 'company_owner',
            'super_admin', 'stock_controller', 'customer_care',
        )
        or is_viewing_company
    )

    context = {
        'company': company,
        'branches': branches,
        'user_branch': user_branch,
        'page_title': 'Point of Sale',
        'page_subtitle': 'Process customer sales',
        'user_role': effective_role,
        'can_view_dashboard': can_view_dashboard,
        'is_viewing_company': is_viewing_company,
        'support_mode': is_viewing_company,
        'enable_tax': enable_tax,
        'tax_rate': tax_rate,
        'auto_print': receipt_settings.get('auto_print', False),
        'receipt_settings': receipt_settings,
        'site_logo_url': company.receipt_logo_url or company.logo_url or '',
        'require_pos_pin': require_pos_pin,
        'pos_pin_hash': '',
        'is_owner': is_owner,
    }
    return render(request, 'epa_shop/pos.html', context)


# ============================================
# SEARCH PRODUCTS
# ============================================
@require_GET
def pos_search_products(request):
    """Search products for POS - Cashiers see only their own branch stock."""
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        search_term = request.GET.get('q', '').strip()
        category_filter = request.GET.get('category', 'all').strip()
        products = []
        cashier_branch = None
        if cashier_branch_id:
            cashier_branch = Branch.objects.filter(id=cashier_branch_id).first()
            if not cashier_branch:
                return JsonResponse({'products': []})

        # ---------- Smartphones ----------
        smartphones = Smartphone.objects.filter(company=company, is_active=True)
        if search_term:
            smartphones = smartphones.filter(
                Q(name__icontains=search_term) |
                Q(brand__icontains=search_term) |
                Q(model__icontains=search_term) |
                Q(product_code__icontains=search_term)
            )
        if category_filter not in ('all', 'phones', 'smartphones'):
            smartphones = smartphones.none()
        for phone in smartphones:
            units_qs = Unit.objects.filter(smartphone=phone, status='available')
            if cashier_branch:
                units_qs = units_qs.filter(branch=cashier_branch)
            units_list = list(units_qs)
            if cashier_branch and not units_list:
                continue
            products.append({
                'product_code': phone.product_code,
                'name': phone.display_name,
                'brand': phone.brand,
                'model': phone.model,
                'category': 'Smartphone',
                'price': float(phone.selling_price),
                'best_price': float(phone.best_price) if phone.best_price else 0,
                'stock': len(units_list),
                'units': [{'identifier': u.identifier, 'status': u.status} for u in units_list],
                'image': phone.image_url,
                'ram': phone.ram or '',
                'storage_capacity': phone.storage_capacity or '',
                'screen_size': phone.screen_size or '',
                'color': phone.color or '',
                'condition': phone.condition or 'new',
                'battery_capacity': phone.battery_capacity or '',
            })

        # ---------- Feature Phones ----------
        featurephones = FeaturePhone.objects.filter(company=company, is_active=True)
        if search_term:
            featurephones = featurephones.filter(
                Q(name__icontains=search_term) |
                Q(brand__icontains=search_term) |
                Q(model__icontains=search_term) |
                Q(product_code__icontains=search_term)
            )
        if category_filter not in ('all', 'phones', 'featurephones'):
            featurephones = featurephones.none()
        for phone in featurephones:
            units_qs = Unit.objects.filter(featurephone=phone, status='available')
            if cashier_branch:
                units_qs = units_qs.filter(branch=cashier_branch)
            units_list = list(units_qs)
            if cashier_branch and not units_list:
                continue
            products.append({
                'product_code': phone.product_code,
                'name': phone.display_name,
                'brand': phone.brand,
                'model': phone.model,
                'category': 'Feature Phone',
                'price': float(phone.selling_price),
                'best_price': float(phone.best_price) if phone.best_price else 0,
                'stock': len(units_list),
                'units': [{'identifier': u.identifier, 'status': u.status} for u in units_list],
                'image': phone.image_url,
                'ram': phone.ram or '',
                'storage_capacity': phone.storage_capacity or '',
                'screen_size': phone.screen_size or '',
                'color': phone.color or '',
                'condition': phone.condition or 'new',
                'battery_capacity': phone.battery_capacity or '',
            })

        # ---------- Electronics ----------
        electronics = Electronic.objects.filter(company=company, is_active=True)
        if search_term:
            electronics = electronics.filter(
                Q(name__icontains=search_term) |
                Q(brand__icontains=search_term) |
                Q(model_number__icontains=search_term) |
                Q(product_code__icontains=search_term)
            )
        if category_filter != 'all' and category_filter != 'electronics':
            electronics = electronics.none()
        for item in electronics:
            units_qs = Unit.objects.filter(electronic=item, status='available')
            if cashier_branch:
                units_qs = units_qs.filter(branch=cashier_branch)
            units_list = list(units_qs)
            if cashier_branch and not units_list:
                continue
            products.append({
                'product_code': item.product_code,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model_number,
                'category': 'Electronics',
                'price': float(item.selling_price),
                'best_price': float(item.best_price) if item.best_price else 0,
                'stock': len(units_list),
                'units': [{'identifier': u.identifier, 'status': u.status} for u in units_list],
                'image': item.image_url,
                'ram': item.ram or '',
                'storage': item.storage or '',
                'processor': item.processor or '',
                'device_type': item.device_type or 'other',
                'screen_size': item.screen_size or '',
                'color': item.color or '',
            })

        # ---------- Accessories ----------
        accessories = Accessory.objects.filter(company=company, is_active=True)
        if search_term:
            accessories = accessories.filter(
                Q(name__icontains=search_term) |
                Q(brand__icontains=search_term) |
                Q(model__icontains=search_term) |
                Q(product_code__icontains=search_term)
            )
        if category_filter != 'all' and category_filter != 'accessories':
            accessories = accessories.none()
        for item in accessories:
            if cashier_branch:
                stock_obj = item.stock_at(cashier_branch)
                branch_qty = stock_obj.quantity_in_stock if stock_obj else 0
                if branch_qty <= 0:
                    continue
                display_stock = branch_qty
            else:
                display_stock = item.total_quantity_in_stock
            products.append({
                'product_code': item.product_code,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model,
                'category': 'Accessories',
                'price': float(item.selling_price),
                'best_price': float(item.best_price) if item.best_price else 0,
                'stock': display_stock,
                'units': [],
                'image': item.image_url,
                'accessory_type': item.accessory_type or 'other',
                'compatible_phone_models': item.compatible_phone_models or '',
            })

        products.sort(key=lambda x: x['name'])
        return JsonResponse({'products': products})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'products': []}, status=500)


@require_GET
def pos_all_units(request):
    """Fetch ALL available units (IMEIs/serials) for the company."""
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        cashier_branch = Branch.objects.filter(id=cashier_branch_id).first() if cashier_branch_id else None

        units = Unit.objects.filter(status='available').filter(
            Q(smartphone__company=company)
            | Q(featurephone__company=company)
            | Q(electronic__company=company)
        )

        if cashier_branch:
            units = units.filter(branch=cashier_branch)

        units_data = []
        for u in units:
            product_code = None
            unit_type = 'IMEI'
            if u.smartphone:
                product_code = u.smartphone.product_code
                unit_type = 'IMEI'
            elif u.featurephone:
                product_code = u.featurephone.product_code
                unit_type = 'IMEI'
            elif u.electronic:
                product_code = u.electronic.product_code
                unit_type = 'Serial'

            if product_code:
                units_data.append({
                    'identifier': u.identifier,
                    'product_code': product_code,
                    'unit_type': unit_type,
                })

        return JsonResponse({'units': units_data})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'units': []}, status=500)


# ============================================
# BARCODE / IMEI / SKU SEARCH
# ============================================
@require_GET
def pos_search_barcode(request):
    """
    Unified barcode / IMEI / serial / product_code lookup for POS.
    Cashiers can only match units in their own branch.
    """
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        q = request.GET.get('q', '').strip()
        if len(q) < 1:
            return JsonResponse({'match': None, 'units': []})
        cashier_branch = Branch.objects.filter(id=cashier_branch_id).first() if cashier_branch_id else None
        if cashier_branch_id and not cashier_branch:
            return JsonResponse({'match': None, 'units': []})

        units_payload = []

        # 1a. SMARTPHONES
        smartphones_qs = Smartphone.objects.filter(company=company, is_active=True)
        seen_phone_codes = set()

        smartphone_units = Unit.objects.filter(
            smartphone__company=company, status='available', identifier__icontains=q
        ).select_related('smartphone')
        if cashier_branch:
            smartphone_units = smartphone_units.filter(branch=cashier_branch)
        for u in smartphone_units:
            p = u.smartphone
            seen_phone_codes.add(p.product_code)
            stock_qs = Unit.objects.filter(smartphone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            units_payload.append({
                'identifier': u.identifier, 'unit_type': 'IMEI', 'category': 'Smartphone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': stock_qs.count(), 'branch_id': u.branch_id,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })
        smartphone_barcode_matches = smartphones_qs.filter(barcode__iexact=q)
        for p in smartphone_barcode_matches:
            if p.product_code in seen_phone_codes:
                continue
            stock_qs = Unit.objects.filter(smartphone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_phone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.barcode, 'unit_type': 'Barcode', 'category': 'Smartphone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })
        smartphone_code_matches = smartphones_qs.filter(product_code__icontains=q)
        for p in smartphone_code_matches:
            if p.product_code in seen_phone_codes:
                continue
            stock_qs = Unit.objects.filter(smartphone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_phone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.product_code, 'unit_type': 'SKU', 'category': 'Smartphone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })

        # 1b. FEATURE PHONES
        featurephones_qs = FeaturePhone.objects.filter(company=company, is_active=True)
        seen_featurephone_codes = set()

        featurephone_units = Unit.objects.filter(
            featurephone__company=company, status='available', identifier__icontains=q
        ).select_related('featurephone')
        if cashier_branch:
            featurephone_units = featurephone_units.filter(branch=cashier_branch)
        for u in featurephone_units:
            p = u.featurephone
            seen_featurephone_codes.add(p.product_code)
            stock_qs = Unit.objects.filter(featurephone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            units_payload.append({
                'identifier': u.identifier, 'unit_type': 'IMEI', 'category': 'Feature Phone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': stock_qs.count(), 'branch_id': u.branch_id,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })
        featurephone_barcode_matches = featurephones_qs.filter(barcode__iexact=q)
        for p in featurephone_barcode_matches:
            if p.product_code in seen_featurephone_codes:
                continue
            stock_qs = Unit.objects.filter(featurephone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_featurephone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.barcode, 'unit_type': 'Barcode', 'category': 'Feature Phone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })
        featurephone_code_matches = featurephones_qs.filter(product_code__icontains=q)
        for p in featurephone_code_matches:
            if p.product_code in seen_featurephone_codes:
                continue
            stock_qs = Unit.objects.filter(featurephone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_featurephone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.product_code, 'unit_type': 'SKU', 'category': 'Feature Phone',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })

        # 2. ELECTRONICS
        electronics_qs = Electronic.objects.filter(company=company, is_active=True)
        seen_elec_codes = set()
        electronic_units = Unit.objects.filter(
            electronic__company=company, status='available', identifier__icontains=q
        ).select_related('electronic')
        if cashier_branch:
            electronic_units = electronic_units.filter(branch=cashier_branch)
        for u in electronic_units:
            p = u.electronic
            seen_elec_codes.add(p.product_code)
            stock_qs = Unit.objects.filter(electronic=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            units_payload.append({
                'identifier': u.identifier, 'unit_type': 'Serial', 'category': 'Electronics',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': stock_qs.count(), 'branch_id': u.branch_id,
                'specs': {
                    'ram': p.ram or '', 'storage': p.storage or '',
                    'processor': p.processor or '', 'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                },
                'image': p.image_url,
            })
        elec_barcode_matches = electronics_qs.filter(barcode__iexact=q)
        for p in elec_barcode_matches:
            if p.product_code in seen_elec_codes:
                continue
            stock_qs = Unit.objects.filter(electronic=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_elec_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.barcode, 'unit_type': 'Barcode', 'category': 'Electronics',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage': p.storage or '',
                    'processor': p.processor or '', 'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                },
                'image': p.image_url,
            })
        elec_code_matches = electronics_qs.filter(product_code__icontains=q)
        for p in elec_code_matches:
            if p.product_code in seen_elec_codes:
                continue
            stock_qs = Unit.objects.filter(electronic=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_elec_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.product_code, 'unit_type': 'SKU', 'category': 'Electronics',
                'product_code': p.product_code, 'name': p.display_name,
                'brand': p.brand, 'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock, 'branch_id': None,
                'specs': {
                    'ram': p.ram or '', 'storage': p.storage or '',
                    'processor': p.processor or '', 'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '', 'color': p.color or '',
                },
                'image': p.image_url,
            })

        # 3. ACCESSORIES
        accessories_qs = Accessory.objects.filter(company=company, is_active=True)
        acc_barcode_matches = accessories_qs.filter(barcode__iexact=q)
        acc_code_matches = accessories_qs.filter(product_code__iexact=q)
        acc_partial_matches = accessories_qs.filter(product_code__icontains=q)
        acc_seen = set()
        acc_combined = []
        for a in list(acc_barcode_matches) + list(acc_code_matches) + list(acc_partial_matches):
            if a.id in acc_seen:
                continue
            acc_seen.add(a.id)
            acc_combined.append(a)
        for a in acc_combined:
            if cashier_branch:
                stock_obj = a.stock_at(cashier_branch)
                branch_qty = stock_obj.quantity_in_stock if stock_obj else 0
                if branch_qty <= 0:
                    continue
                display_stock = branch_qty
            else:
                display_stock = a.total_quantity_in_stock
            if a.barcode and a.barcode.lower() == q.lower():
                identifier = a.barcode
                unit_type_label = 'Barcode'
            else:
                identifier = a.product_code
                unit_type_label = 'SKU'
            units_payload.append({
                'identifier': identifier, 'unit_type': unit_type_label, 'category': 'Accessories',
                'product_code': a.product_code, 'name': a.display_name,
                'brand': a.brand, 'model': a.model,
                'price': float(a.selling_price),
                'best_price': float(a.best_price) if a.best_price else 0,
                'stock': display_stock, 'branch_id': None,
                'specs': {
                    'accessory_type': a.accessory_type or 'other',
                    'compatible_phone_models': a.compatible_phone_models or '',
                },
                'image': a.image_url,
            })

        def _match_rank(u):
            ident = (u.get('identifier') or '').lower()
            code = (u.get('product_code') or '').lower()
            qt = q.lower()
            if ident == qt:
                return (0, ident)
            if code == qt:
                return (1, ident)
            if qt in ident or qt in code:
                return (2, ident)
            return (3, ident)

        units_payload.sort(key=_match_rank)
        match = units_payload[0] if units_payload else None
        return JsonResponse({'match': match, 'units': units_payload})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'match': None, 'units': []}, status=500)


@require_GET
def pos_search_imei(request):
    """Search IMEI/Serial for POS — scoped by branch and optionally product_code."""
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        search_term = request.GET.get('q', '').strip()
        product_code = request.GET.get('product_code', '').strip()

        if not search_term and not product_code:
            return JsonResponse({'units': []})

        cashier_branch = Branch.objects.filter(id=cashier_branch_id).first() if cashier_branch_id else None
        if cashier_branch_id and not cashier_branch:
            return JsonResponse({'units': []})

        results = []

        # --- SMARTPHONES ---
        smartphone_units = Unit.objects.filter(
            smartphone__company=company, status='available'
        ).select_related('smartphone')
        if cashier_branch:
            smartphone_units = smartphone_units.filter(branch=cashier_branch)
        if search_term:
            smartphone_units = smartphone_units.filter(identifier__icontains=search_term)
        if product_code:
            smartphone_units = smartphone_units.filter(smartphone__product_code=product_code)

        for unit in smartphone_units:
            results.append({
                'identifier': unit.identifier,
                'product_code': unit.smartphone.product_code,
                'product_name': unit.smartphone.display_name,
                'brand': unit.smartphone.brand,
                'model': unit.smartphone.model,
                'category': 'Smartphone',
                'price': float(unit.smartphone.selling_price),
                'best_price': float(unit.smartphone.best_price) if unit.smartphone.best_price else 0,
                'unit_type': 'IMEI',
                'specs': (
                    f"RAM: {unit.smartphone.ram} | ROM: {unit.smartphone.storage_capacity}"
                    if unit.smartphone.ram and unit.smartphone.storage_capacity else ''
                ),
            })

        # --- FEATURE PHONES ---
        featurephone_units = Unit.objects.filter(
            featurephone__company=company, status='available'
        ).select_related('featurephone')
        if cashier_branch:
            featurephone_units = featurephone_units.filter(branch=cashier_branch)
        if search_term:
            featurephone_units = featurephone_units.filter(identifier__icontains=search_term)
        if product_code:
            featurephone_units = featurephone_units.filter(featurephone__product_code=product_code)

        for unit in featurephone_units:
            results.append({
                'identifier': unit.identifier,
                'product_code': unit.featurephone.product_code,
                'product_name': unit.featurephone.display_name,
                'brand': unit.featurephone.brand,
                'model': unit.featurephone.model,
                'category': 'Feature Phone',
                'price': float(unit.featurephone.selling_price),
                'best_price': float(unit.featurephone.best_price) if unit.featurephone.best_price else 0,
                'unit_type': 'IMEI',
                'specs': (
                    f"RAM: {unit.featurephone.ram} | ROM: {unit.featurephone.storage_capacity}"
                    if unit.featurephone.ram and unit.featurephone.storage_capacity else ''
                ),
            })

        # --- ELECTRONICS ---
        electronic_units = Unit.objects.filter(
            electronic__company=company, status='available'
        ).select_related('electronic')
        if cashier_branch:
            electronic_units = electronic_units.filter(branch=cashier_branch)
        if search_term:
            electronic_units = electronic_units.filter(identifier__icontains=search_term)
        if product_code:
            electronic_units = electronic_units.filter(electronic__product_code=product_code)

        for unit in electronic_units:
            results.append({
                'identifier': unit.identifier,
                'product_code': unit.electronic.product_code,
                'product_name': unit.electronic.display_name,
                'brand': unit.electronic.brand,
                'model': unit.electronic.model_number,
                'category': 'Electronics',
                'price': float(unit.electronic.selling_price),
                'best_price': float(unit.electronic.best_price) if unit.electronic.best_price else 0,
                'unit_type': 'Serial',
                'specs': (
                    f"RAM: {unit.electronic.ram} | Storage: {unit.electronic.storage}"
                    if unit.electronic.ram and unit.electronic.storage else ''
                ),
            })

        return JsonResponse({'units': results})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e), 'units': []}, status=500)


@require_GET
def pos_get_branches(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        if cashier_branch_id:
            branches = Branch.objects.filter(company=company, is_active=True, id=cashier_branch_id)
        else:
            branches = Branch.objects.filter(company=company, is_active=True)
        branch_data = [{
            'id': branch.id, 'name': branch.name,
            'code': branch.code, 'currency_symbol': branch.currency_symbol,
        } for branch in branches]
        return JsonResponse({'branches': branch_data})
    except Exception as e:
        return JsonResponse({'error': str(e), 'branches': []}, status=500)


@require_GET
def pos_tax_preview(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        enable_tax, tax_rate = get_pos_tax_config(company)
        payload = {'enable_tax': enable_tax, 'tax_rate': tax_rate,
                   'subtotal': None, 'tax': None, 'total': None}
        subtotal_raw = request.GET.get('subtotal')
        if subtotal_raw is not None:
            try:
                subtotal = Decimal(str(subtotal_raw))
                if enable_tax and tax_rate > 0:
                    tax = (subtotal * Decimal(str(tax_rate)) / Decimal('100')).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP)
                else:
                    tax = Decimal('0')
                payload['subtotal'] = float(subtotal)
                payload['tax'] = float(tax)
                payload['total'] = float(subtotal + tax)
            except Exception:
                pass
        return JsonResponse(payload)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# POS SALES
# ============================================
@require_GET
def pos_today_sales(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        today = timezone.now().date()

        sales_qs = Sale.objects.filter(company=company, sale_date__date=today)

        field_names = {f.name for f in Sale._meta.get_fields()}
        exclude_q = Q()
        if 'payment_status' in field_names:
            exclude_q |= Q(payment_status__in=[
                'refunded', 'returned', 'reversed', 'reverted', 'void', 'voided', 'cancelled', 'canceled',
            ])
        if 'status' in field_names:
            exclude_q |= Q(status__in=[
                'refunded', 'returned', 'reversed', 'reverted', 'void', 'voided', 'cancelled', 'canceled',
            ])
        for flag in ('is_refunded', 'is_returned', 'is_reversed', 'is_reverted', 'is_void'):
            if flag in field_names:
                exclude_q |= Q(**{flag: True})
        if exclude_q:
            sales_qs = sales_qs.exclude(exclude_q)

        sales_qs = sales_qs.order_by('-sale_date')

        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)
        if cashier.get('role') == 'company_cashier' and not cashier.get('is_owner'):
            sales_qs = sales_qs.filter(sold_by_id=cashier['id'])

        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                cashier_name = (
                    s.sold_by.get_full_name() or s.sold_by.username
                    if hasattr(s.sold_by, 'get_full_name')
                    else str(s.sold_by)
                )
            sales_data.append({
                'id': s.id,
                'receipt_number': s.company_sale_id,
                'sale_date': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'customer_phone': s.customer_phone or '',
                'cashier_name': cashier_name,
                'total': float(s.net_amount),
                'payment_method': s.payment_method,
                'status': s.payment_status,
            })
        return JsonResponse(sales_data, safe=False)
    except Exception as e:
        import traceback
        print("=== POS TODAY SALES ERROR ===")
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


@require_GET
def pos_pending_sales(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        sales_qs = Sale.objects.filter(
            company=company,
            payment_status__in=['pending', 'unpaid', 'partially_paid']
        ).order_by('-sale_date')
        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)
        if cashier.get('role') == 'company_cashier' and not cashier.get('is_owner'):
            sales_qs = sales_qs.filter(sold_by_id=cashier['id'])
        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                if hasattr(s.sold_by, 'get_full_name'):
                    cashier_name = s.sold_by.get_full_name() or s.sold_by.username
                else:
                    cashier_name = str(s.sold_by)
            sales_data.append({
                'id': s.id,
                'receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
                'sale_date': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'customer_phone': s.customer_phone or '',
                'cashier_name': cashier_name,
                'total': float(s.net_amount),
                'payment_method': s.payment_method,
                'status': s.payment_status,
            })
        return JsonResponse(sales_data, safe=False)
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


@require_GET
def pos_company_sales_history(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err
        sales_qs = Sale.objects.filter(company=company).order_by('-sale_date')
        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)
        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                if hasattr(s.sold_by, 'get_full_name'):
                    cashier_name = s.sold_by.get_full_name() or s.sold_by.username
                else:
                    cashier_name = str(s.sold_by)
            status = 'Synced' if s.payment_status == 'paid' else 'Pending'
            sales_data.append({
                'id': s.id,
                'local_receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
                'type': 'Sale', 'created_at': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'total': float(s.net_amount),
                'status': status, 'cashier_name': cashier_name,
            })
        return JsonResponse(sales_data, safe=False)
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# POS ORDERS (Pending / Pay Later)
# ============================================
@require_GET
def pos_pending_orders(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        sales_qs = Sale.objects.filter(
            company=company,
            payment_status__in=['pending', 'unpaid', 'partially_paid'],
        ).order_by('-sale_date')

        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)

        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                if hasattr(s.sold_by, 'get_full_name'):
                    cashier_name = s.sold_by.get_full_name() or s.sold_by.username
                else:
                    cashier_name = str(s.sold_by)
            sales_data.append({
                'id': s.id,
                'receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
                'sale_date': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'customer_phone': s.customer_phone or '',
                'cashier_name': cashier_name,
                'total': float(s.net_amount),
                'paid_amount': float(getattr(s, 'paid_amount', 0) or 0),
                'balance_due': float(getattr(s, 'balance_due', 0) or 0),
                'payment_method': s.payment_method,
                'status': s.payment_status,
            })
        return JsonResponse(sales_data, safe=False)
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


@require_GET
def pos_today_orders(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        today = timezone.now().date()
        sales_qs = Sale.objects.filter(
            company=company,
            sale_date__date=today,
            payment_status__in=['pending', 'unpaid', 'partially_paid'],
        ).order_by('-sale_date')

        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)

        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                cashier_name = s.sold_by.get_full_name() or s.sold_by.username
            sales_data.append({
                'id': s.id,
                'receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
                'sale_date': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'customer_phone': s.customer_phone or '',
                'cashier_name': cashier_name,
                'total': float(s.net_amount),
                'paid_amount': float(getattr(s, 'paid_amount', 0) or 0),
                'balance_due': float(getattr(s, 'balance_due', 0) or 0),
                'payment_method': s.payment_method,
                'status': s.payment_status,
            })
        return JsonResponse(sales_data, safe=False)
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


@require_POST
@csrf_exempt
def pos_sale_add_payment(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        data = json.loads(request.body)
        sale_id = data.get('sale_id')
        amount = Decimal(str(data.get('amount') or 0))
        method = (data.get('payment_method') or 'cash').strip().lower()
        reference = (data.get('reference') or '').strip()

        if not sale_id or amount <= 0:
            return JsonResponse(
                {'error': 'sale_id and a positive amount are required.'}, status=400)

        sale = Sale.objects.filter(id=sale_id, company=company).first()
        if not sale:
            return JsonResponse({'error': 'Sale not found.'}, status=404)

        if cashier_branch_id and sale.branch_id and sale.branch_id != cashier_branch_id:
            return JsonResponse({'error': 'Sale belongs to another branch.'}, status=403)

        if sale.payment_status == 'paid':
            return JsonResponse({'error': 'Sale is already fully paid.'}, status=400)

        total = Decimal(str(sale.net_amount or 0))
        already_paid = Decimal(str(sale.paid_amount or 0))
        remaining = max(Decimal('0.00'), total - already_paid)

        if amount > remaining + Decimal('0.01'):
            return JsonResponse(
                {'error': f'Amount exceeds remaining balance of {remaining:.2f}.'},
                status=400,
            )

        amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        new_paid = (already_paid + amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        new_balance = max(Decimal('0.00'), total - new_paid).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP)
        new_status = 'paid' if new_balance <= Decimal('0.01') else 'partially_paid'

        sale.paid_amount = new_paid
        sale.balance_due = new_balance
        sale.payment_status = new_status
        if not sale.payment_method:
            sale.payment_method = method
        sale.save(update_fields=['paid_amount', 'balance_due', 'payment_status', 'payment_method'])

        return JsonResponse({
            'success': True,
            'sale_id': sale.id,
            'new_paid': float(new_paid),
            'new_balance': float(new_balance),
            'payment_status': new_status,
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# POS CUSTOMERS
# ============================================
@require_GET
def pos_customer_list(request):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        customers_qs = Customer.objects.filter(company=company).order_by('full_name')
        customers_data = []
        for c in customers_qs:
            matched_qs = Sale.objects.filter(
                company=company, payment_status='paid',
            ).filter(
                Q(customer=c) | Q(customer_phone=c.phone_number)
            ).distinct()

            total_sales_amount = sum(float(s.net_amount or 0) for s in matched_qs)
            points = int(total_sales_amount // 100)

            customers_data.append({
                'id': c.id,
                'name': c.full_name,
                'email': c.email or '',
                'phone': c.phone_number or '',
                'total_sales': total_sales_amount,
                'points': points,
            })

        return JsonResponse({'customers': customers_data})
    except Exception as e:
        import traceback
        print("\n=== POS CUSTOMER LIST ERROR ===")
        print(traceback.format_exc())
        print("===============================\n")
        return JsonResponse({'error': str(e), 'customers': []}, status=500)


@require_GET
def pos_customer_sales(request, customer_id):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        customer = Customer.objects.filter(id=customer_id, company=company).first()
        if not customer:
            return JsonResponse({'sales': []})

        sales_qs = Sale.objects.filter(
            company=company, payment_status='paid',
        ).filter(
            Q(customer=customer) | Q(customer_phone=customer.phone_number)
        ).distinct()

        if cashier_branch_id:
            sales_qs = sales_qs.filter(branch_id=cashier_branch_id)
        sales_qs = sales_qs.order_by('-sale_date')

        data = [{
            'id': s.id,
            'receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
            'date': s.sale_date.isoformat(),
            'total': float(s.net_amount),
            'payment_method': s.payment_method,
        } for s in sales_qs]
        return JsonResponse({'sales': data})
    except Exception as e:
        import traceback; print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'sales': []}, status=500)


@require_GET
def pos_customer_orders(request, customer_id):
    try:
        company, cashier, cashier_branch_id, err = _pos_scope(request)
        if err:
            return err

        customer = Customer.objects.filter(id=customer_id, company=company).first()
        if not customer:
            return JsonResponse({'orders': []})

        orders_qs = Sale.objects.filter(
            company=company, payment_status='pending',
        ).filter(
            Q(customer=customer) | Q(customer_phone=customer.phone_number)
        ).distinct()

        if cashier_branch_id:
            orders_qs = orders_qs.filter(branch_id=cashier_branch_id)
        orders_qs = orders_qs.order_by('-sale_date')

        data = [{
            'id': s.id,
            'receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
            'date': s.sale_date.isoformat(),
            'total': float(s.net_amount),
            'status': s.payment_status,
        } for s in orders_qs]
        return JsonResponse({'orders': data})
    except Exception as e:
        import traceback; print(traceback.format_exc())
        return JsonResponse({'error': str(e), 'orders': []}, status=500)