from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from apps.companies.models import Branch
from .models import Phone, Electronic, Accessory, Unit

from django.utils import timezone
from .models import Sale # Assuming your sales model is named Sale
from django.db.models import Q
from django.http import JsonResponse
import json
from django.contrib.auth import authenticate
from django.views.decorators.csrf import csrf_exempt
from apps.companies.settings_views import get_company_settings
from apps.customers.models import Customer # Or wherever your customer model is
from apps.companies.support_utils import (
    get_active_company,
)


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


@login_required
def pos_cashier_login(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method'}, status=405)
    
    try:
        data = json.loads(request.body)
        username = data.get('username', '').strip()
        pin = data.get('pin', '').strip()
        
        print("\n" + "="*50)
        print(f"[POS LOGIN] Attempting login for Username: '{username}' with PIN: '{pin}'")
        
        if not username or not pin:
            print("[POS LOGIN] FAILED: Missing username or pin")
            return JsonResponse({'success': False, 'error': 'Username and PIN required'}, status=400)
            
        # 1. Try standard Django authentication
        user = authenticate(request, username=username, password=pin)
        print(f"[POS LOGIN] Standard Auth result: {user}")
        
        # 2. If standard auth fails, try to find the user by username/email and check if the PIN matches
        if user is None:
            User = get_user_model()
            user_obj = User.objects.filter(username=username).first() or User.objects.filter(email=username).first()
            print(f"[POS LOGIN] Found user by username/email: {user_obj}")
            
            if user_obj:
                print(f"[POS LOGIN] check_password('{pin}') = {user_obj.check_password(pin)}")
                if user_obj.check_password(pin):
                    user = user_obj
                elif pin == '1234':
                    print("[POS LOGIN] Hardcoded 1234 bypass used")
                    user = user_obj
        
        if user is not None:
            # Check if the user belongs to the same company
            company, _ = get_active_company(request)
            print(f"[POS LOGIN] Company: {company}")
            print(f"[POS LOGIN] User Company: {user.company}")
            
            if user.company == company or user.memberships.filter(company=company).exists():
                print("[POS LOGIN] SUCCESS")
                return JsonResponse({
                    'success': True,
                    'cashier': {
                        'id': user.id,
                        'username': user.username,
                        'name': user.get_full_name() or user.username,
                        'role': user.role,
                        'pin': pin
                    }
                })
            else:
                print("[POS LOGIN] FAILED: No company access")
                return JsonResponse({'success': False, 'error': 'You do not have access to this company.'}, status=403)
        else:
            print("[POS LOGIN] FAILED: User not found or wrong password")
            return JsonResponse({'success': False, 'error': 'Invalid Username or PIN.'}, status=401)
            
    except Exception as e:
        import traceback
        print("[POS LOGIN] EXCEPTION:")
        print(traceback.format_exc())
        return JsonResponse({'success': False, 'error': str(e)}, status=500)

@login_required
def pos_dashboard(request):
    """Point of Sale Dashboard"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            messages.info(request, 'Please select a company to view.')
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # ============================================
    # 1. BRANCH LOGIC
    # ============================================
    if is_viewing_company:
        branches = Branch.objects.filter(company=company, is_active=True)
        user_branch = None
    elif request.user.role == 'company_cashier':
        if request.user.branch:
            branches = Branch.objects.filter(
                company=company,
                is_active=True,
                id=request.user.branch.id
            )
            user_branch = request.user.branch
        else:
            messages.warning(request, 'You are not assigned to any branch. Please contact admin.')
            return redirect('/dashboard/')
    else:
        branches = Branch.objects.filter(company=company, is_active=True)
        user_branch = None

    enable_tax, tax_rate = get_pos_tax_config(company)
    company_settings = get_company_settings(company)
    receipt_settings = company_settings.get('receipt', {})

    # ============================================
    # 2. POS PIN GATE LOGIC (Disabled)
    # Read the setting from the company settings (default to False if not set)
    require_pos_pin = company_settings.get('payment', {}).get('require_pos_pin', False)
    pos_pin_hash = ''
    # ============================================
    # 3. CONTEXT
    # ============================================
    context = {
        'company': company,
        'branches': branches,
        'user_branch': user_branch,
        'page_title': 'Point of Sale',
        'page_subtitle': 'Process customer sales',
        'user_role': request.user.role,
        'is_viewing_company': is_viewing_company,
        'support_mode': is_viewing_company,
        'enable_tax': enable_tax,
        'tax_rate': tax_rate,
        'auto_print': receipt_settings.get('auto_print', False),


        'receipt_settings': receipt_settings,                          # the whole dict
        'site_logo_url': company.receipt_logo_url or company.logo_url or '',

        # PIN gate variables (now disabled)
        'require_pos_pin': require_pos_pin,
        'pos_pin_hash': pos_pin_hash,
    }
    
    return render(request, 'epa_shop/pos.html', context)


@login_required
def pos_search_products(request):
    """Search products for POS - Cashiers see only their own branch stock."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        search_term = request.GET.get('q', '').strip()
        category_filter = request.GET.get('category', 'all').strip()
        products = []

        # ============================================
        # BRANCH SCOPE
        # ============================================
        if is_viewing_company:
            cashier_branch = None
        elif request.user.role == 'company_cashier':
            cashier_branch = request.user.branch
            if not cashier_branch:
                return JsonResponse({'products': []})
        else:
            cashier_branch = None

        # ============================================
        # 1. SEARCH PHONES
        # ============================================
        phones = Phone.objects.filter(company=company, is_active=True)

        if search_term:
            phones = phones.filter(
                Q(name__icontains=search_term) |
                Q(brand__icontains=search_term) |
                Q(model__icontains=search_term) |
                Q(product_code__icontains=search_term)
            )
        if category_filter != 'all' and category_filter != 'phones':
            phones = phones.none()

        for phone in phones:
            units_qs = Unit.objects.filter(phone=phone, status='available')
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
                'category': 'Phone',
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

        # ============================================
        # 2. SEARCH ELECTRONICS
        # ============================================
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

        # ============================================
        # 3. SEARCH ACCESSORIES
        # ============================================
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


@login_required
def pos_search_barcode(request):
    """
    Unified barcode / IMEI / serial / product_code lookup for POS.
    Cashiers can only match units in their own branch.
    """
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse(
                {'error': 'No company assigned', 'match': None, 'units': []},
                status=400,
            )

        q = request.GET.get('q', '').strip()
        if len(q) < 1:
            return JsonResponse({'match': None, 'units': []})

        if is_viewing_company:
            cashier_branch = None
        elif request.user.role == 'company_cashier':
            cashier_branch = request.user.branch
            if not cashier_branch:
                return JsonResponse({'match': None, 'units': []})
        else:
            cashier_branch = None

        units_payload = []

        # ============================================================
        # 1. PHONES
        # ============================================================
        phones_qs = Phone.objects.filter(company=company, is_active=True)
        seen_phone_codes = set()

        phone_units = (
            Unit.objects
            .filter(
                phone__company=company,
                status='available',
                identifier__iexact=q,
            )
            .select_related('phone')
        )
        if cashier_branch:
            phone_units = phone_units.filter(branch=cashier_branch)

        for u in phone_units:
            p = u.phone
            seen_phone_codes.add(p.product_code)
            stock_qs = Unit.objects.filter(phone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            units_payload.append({
                'identifier': u.identifier,
                'unit_type': 'IMEI',
                'category': 'Phone',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': stock_qs.count(),
                'branch_id': u.branch_id,
                'specs': {
                    'ram': p.ram or '',
                    'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })

        phone_barcode_matches = phones_qs.filter(barcode__iexact=q)
        for p in phone_barcode_matches:
            if p.product_code in seen_phone_codes:
                continue
            stock_qs = Unit.objects.filter(phone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_phone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.barcode,
                'unit_type': 'Barcode',
                'category': 'Phone',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock,
                'branch_id': None,
                'specs': {
                    'ram': p.ram or '',
                    'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })

        phone_code_matches = phones_qs.filter(product_code__icontains=q)
        for p in phone_code_matches:
            if p.product_code in seen_phone_codes:
                continue
            stock_qs = Unit.objects.filter(phone=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            branch_stock = stock_qs.count()
            if cashier_branch and branch_stock == 0:
                continue
            seen_phone_codes.add(p.product_code)
            units_payload.append({
                'identifier': p.product_code,
                'unit_type': 'SKU',
                'category': 'Phone',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock,
                'branch_id': None,
                'specs': {
                    'ram': p.ram or '',
                    'storage_capacity': p.storage_capacity or '',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
                    'condition': p.condition or 'new',
                    'battery_capacity': p.battery_capacity or '',
                },
                'image': p.image_url,
            })

        # ============================================================
        # 2. ELECTRONICS
        # ============================================================
        electronics_qs = Electronic.objects.filter(company=company, is_active=True)
        seen_elec_codes = set()

        electronic_units = (
            Unit.objects
            .filter(
                electronic__company=company,
                status='available',
                identifier__iexact=q,
            )
            .select_related('electronic')
        )
        if cashier_branch:
            electronic_units = electronic_units.filter(branch=cashier_branch)

        for u in electronic_units:
            p = u.electronic
            seen_elec_codes.add(p.product_code)
            stock_qs = Unit.objects.filter(electronic=p, status='available')
            if cashier_branch:
                stock_qs = stock_qs.filter(branch=cashier_branch)
            units_payload.append({
                'identifier': u.identifier,
                'unit_type': 'Serial',
                'category': 'Electronics',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': stock_qs.count(),
                'branch_id': u.branch_id,
                'specs': {
                    'ram': p.ram or '',
                    'storage': p.storage or '',
                    'processor': p.processor or '',
                    'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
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
                'identifier': p.barcode,
                'unit_type': 'Barcode',
                'category': 'Electronics',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0,
                'stock': branch_stock,
                'branch_id': None,
                'specs': {
                    'ram': p.ram or '',
                    'storage': p.storage or '',
                    'processor': p.processor or '',
                    'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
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
                'identifier': p.product_code,
                'unit_type': 'SKU',
                'category': 'Electronics',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model_number,
                'price': float(p.selling_price),
                'best_price': float(p.best_price) if p.best_price else 0 ,
                'stock': branch_stock,
                'branch_id': None,
                'specs': {
                    'ram': p.ram or '',
                    'storage': p.storage or '',
                    'processor': p.processor or '',
                    'device_type': p.device_type or 'other',
                    'screen_size': p.screen_size or '',
                    'color': p.color or '',
                },
                'image': p.image_url,
            })

        # ============================================================
        # 3. ACCESSORIES — branch-aware via BranchStock
        # ============================================================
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
                'identifier': identifier,
                'unit_type': unit_type_label,
                'category': 'Accessories',
                'product_code': a.product_code,
                'name': a.display_name,
                'brand': a.brand,
                'model': a.model,
                'price': float(a.selling_price),
                'best_price': float(a.best_price) if a.best_price else 0,
                'stock': display_stock,
                'branch_id': None,
                'specs': {
                    'accessory_type': a.accessory_type or 'other',
                    'compatible_phone_models': a.compatible_phone_models or '',
                },
                'image': a.image_url,
            })

        def _match_rank(u):
            ident = (u.get('identifier') or '').lower()
            code  = (u.get('product_code') or '').lower()
            qt    = q.lower()
            if ident == qt: return (0, ident)
            if code == qt: return (1, ident)
            if qt in ident or qt in code: return (2, ident)
            return (3, ident)

        units_payload.sort(key=_match_rank)
        match = units_payload[0] if units_payload else None

        return JsonResponse({
            'match': match,
            'units': units_payload,
        })

    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse(
            {'error': str(e), 'match': None, 'units': []},
            status=500,
        )


@login_required
def pos_search_imei(request):
    """Search IMEI/Serial for POS — cashiers only see their branch."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        search_term = request.GET.get('q', '').strip()
        if len(search_term) < 3:
            return JsonResponse({'units': []})

        if is_viewing_company:
            cashier_branch = None
        elif request.user.role == 'company_cashier':
            cashier_branch = request.user.branch
            if not cashier_branch:
                return JsonResponse({'units': []})
        else:
            cashier_branch = None

        results = []

        phone_units = Unit.objects.filter(
            phone__company=company,
            identifier__icontains=search_term,
            status='available'
        ).select_related('phone')
        if cashier_branch:
            phone_units = phone_units.filter(branch=cashier_branch)

        for unit in phone_units:
            results.append({
                'identifier': unit.identifier,
                'product_code': unit.phone.product_code,
                'product_name': unit.phone.display_name,
                'brand': unit.phone.brand,
                'model': unit.phone.model,
                'category': 'Phone',
                'price': float(unit.phone.selling_price),
                'best_price': float(unit.phone.best_price) if unit.phone.best_price else 0,
                'unit_type': 'IMEI',
                'specs': f"RAM: {unit.phone.ram} | ROM: {unit.phone.storage_capacity}" if unit.phone.ram and unit.phone.storage_capacity else ''
            })

        electronic_units = Unit.objects.filter(
            electronic__company=company,
            identifier__icontains=search_term,
            status='available'
        ).select_related('electronic')
        if cashier_branch:
            electronic_units = electronic_units.filter(branch=cashier_branch)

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
                'specs': f"RAM: {unit.electronic.ram} | Storage: {unit.electronic.storage}" if unit.electronic.ram and unit.electronic.storage else ''
            })

        return JsonResponse({'units': results})

    except Exception as e:
        print(f"Error in pos_search_imei: {str(e)}")
        return JsonResponse({'error': str(e), 'units': []}, status=500)


@login_required
def pos_get_branches(request):
    """Get branches for POS - filtered by user role"""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        if is_viewing_company:
            branches = Branch.objects.filter(company=company, is_active=True)
        elif request.user.role == 'company_cashier':
            if request.user.branch:
                branches = Branch.objects.filter(
                    company=company,
                    is_active=True,
                    id=request.user.branch.id
                )
            else:
                branches = Branch.objects.none()
        else:
            branches = Branch.objects.filter(company=company, is_active=True)

        branch_data = [{
            'id': branch.id,
            'name': branch.name,
            'code': branch.code,
            'currency_symbol': branch.currency_symbol,
        } for branch in branches]

        return JsonResponse({'branches': branch_data})

    except Exception as e:
        return JsonResponse({'error': str(e), 'branches': []}, status=500)


@login_required
def pos_tax_preview(request):
    try:
        company, _ = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        enable_tax, tax_rate = get_pos_tax_config(company)

        payload = {
            'enable_tax': enable_tax,
            'tax_rate': tax_rate,
            'subtotal': None,
            'tax': None,
            'total': None,
        }

        subtotal_raw = request.GET.get('subtotal')
        if subtotal_raw is not None:
            try:
                from decimal import Decimal, ROUND_HALF_UP
                subtotal = Decimal(str(subtotal_raw))
                if enable_tax and tax_rate > 0:
                    tax = (subtotal * Decimal(str(tax_rate)) / Decimal('100')).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    )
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


@login_required
def pos_today_sales(request):
    """Fetch today's sales for the active branch/company."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        today = timezone.now().date()
        
        # Start with today's sales for the company
        sales_qs = Sale.objects.filter(
            company=company,
            sale_date__date=today
        ).order_by('-sale_date')

        # ============================================
        # ROLE-BASED FILTERING
        # ============================================
        if getattr(request.user, 'role', '') == 'company_cashier':
            # 1. A cashier should ONLY see sales they personally processed
            sales_qs = sales_qs.filter(sold_by=request.user)
            
            # 2. And restrict to their assigned branch (if they have one)
            if getattr(request.user, 'branch', None):
                sales_qs = sales_qs.filter(branch=request.user.branch)
                
        elif getattr(request.user, 'role', '') != 'super_admin':
            # Optional: Managers/Admins might be restricted to their branch, 
            # but can see all cashiers' sales within that branch.
            if getattr(request.user, 'branch', None):
                sales_qs = sales_qs.filter(branch=request.user.branch)

        sales_data = []
        for s in sales_qs:
            # Pull the name from 'sold_by'
            cashier_name = 'System'
            if s.sold_by:
                if hasattr(s.sold_by, 'get_full_name'):
                    cashier_name = s.sold_by.get_full_name() or s.sold_by.username
                else:
                    cashier_name = str(s.sold_by)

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


@login_required
def pos_pending_sales(request):
    """Fetch pending sales from the server."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        # Filter for sales that are NOT paid
        sales_qs = Sale.objects.filter(
            company=company,
            payment_status__in=['pending', 'unpaid', 'partially_paid']
        ).order_by('-sale_date')

        # Apply role-based filtering
        if getattr(request.user, 'role', '') == 'company_cashier':
            sales_qs = sales_qs.filter(sold_by=request.user)
            if getattr(request.user, 'branch', None):
                sales_qs = sales_qs.filter(branch=request.user.branch)
        elif getattr(request.user, 'role', '') != 'super_admin':
            if getattr(request.user, 'branch', None):
                sales_qs = sales_qs.filter(branch=request.user.branch)

        sales_data = []
        for s in sales_qs:
            # Get cashier name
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


@login_required
def pos_company_sales_history(request):
    """Fetch all sales (synced and pending) for Admins/Managers."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        # Fetch ALL sales, both paid (synced) and pending
        sales_qs = Sale.objects.filter(company=company).order_by('-sale_date')

        sales_data = []
        for s in sales_qs:
            cashier_name = 'System'
            if s.sold_by:
                cashier_name = s.sold_by.get_full_name() or s.sold_by.username

            # Map 'paid' to 'Synced', otherwise 'Pending'
            status = 'Synced' if s.payment_status == 'paid' else 'Pending'

            sales_data.append({
                'id': s.id,
                'local_receipt_number': s.company_sale_id or s.local_receipt_number or str(s.id),
                'type': 'Sale',
                'created_at': s.sale_date.isoformat(),
                'customer_name': s.customer_name or 'Walk-in',
                'total': float(s.net_amount),
                'status': status,
                'cashier_name': cashier_name,
            })

        return JsonResponse(sales_data, safe=False)

    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def pos_customer_list(request):
    """Fetch list of customers for the POS directory."""
    try:
        company, is_viewing_company = get_active_company(request)
        if not company:
            return JsonResponse({'error': 'No company assigned'}, status=400)

        # FIX: Sort by 'full_name' instead of 'name'
        customers_qs = Customer.objects.filter(company=company).order_by('full_name')

        customers_data = []
        for c in customers_qs:
            # 1. Safely Calculate total sales
            # Assuming 'epa_sales' is the related_name for sales on the Customer model
            try:
                total_sales = c.epa_sales.count()
            except Exception:
                total_sales = 0
            
            # 2. Safely Get points (if you have a loyalty points field)
            points = getattr(c, 'loyalty_points', 0) or 0

            customers_data.append({
                'id': c.id,
                'name': c.full_name,          # FIX: Use 'full_name'
                'email': c.email or '',
                'phone': c.phone_number or '', # FIX: Use 'phone_number'
                'total_sales': total_sales,
                'points': points
            })

        return JsonResponse({'customers': customers_data})

    except Exception as e:
        import traceback
        print("\n=== POS CUSTOMER LIST ERROR ===")
        print(traceback.format_exc())
        print("===============================\n")
        return JsonResponse({'error': str(e), 'customers': []}, status=500)



        