# apps/epa_shop/dashboard_views.py
import json
import logging
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Sum, Q
from django.utils import timezone
from datetime import timedelta, date
from django.contrib.contenttypes.models import ContentType
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

from .models import (
    Electronic, Smartphone, FeaturePhone, Accessory, Sale, Unit, SaleItem, Owner
)
from apps.companies.models import Company

logger = logging.getLogger(__name__)

DASHBOARD_LOCK_ROLES = {
    'company_admin',
    'super_admin',
    'company_manager',
    'stock_controller',
    'company_owner',
}


def get_active_company(request):
    user = request.user
    membership = getattr(request, 'membership', None)
    if membership and getattr(membership, 'company_id', None):
        return membership.company, False
    if user.is_authenticated:
        mid = request.session.get('active_membership_id')
        if mid:
            m = user.memberships.filter(pk=mid, is_active=True).select_related('company').first()
            if m and m.company:
                return m.company, False
        tid = request.session.get('current_tenant_id')
        if tid:
            m = user.memberships.filter(company_id=tid, is_active=True).select_related('company').first()
            if m and m.company:
                return m.company, False

    tenant_company = getattr(request, 'tenant_company', None)
    if tenant_company is not None:
        user_company = getattr(user, 'company', None) if user.is_authenticated else None
        if (not user.is_authenticated or user.role == 'super_admin' or user_company == tenant_company):
            return tenant_company, False

    if user.is_authenticated and user.role == 'super_admin':
        viewing_company_id = request.session.get('viewing_company_id')
        if viewing_company_id:
            try:
                company = Company.objects.get(id=viewing_company_id)
                return company, True
            except Company.DoesNotExist:
                request.session.pop('viewing_company_id', None)
                request.session.pop('support_mode', None)
                request.session.pop('support_started_at', None)

    if user.is_authenticated and user.company:
        return user.company, False

    return None, False


def get_active_sales(company):
    """
    Return Sale queryset for `company` excluding refunded, returned,
    reversed, and reverted sales.
    """
    qs = Sale.objects.filter(company=company)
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
    for flag in ('is_refunded', 'is_returned', 'is_reversed', 'is_reverted', 'is_void', 'is_cancelled', 'is_canceled'):
        if flag in field_names:
            exclude_q |= Q(**{flag: True})

    if exclude_q:
        qs = qs.exclude(exclude_q)

    return qs


def _payment_totals(qs):
    total_cash = 0
    total_mpesa = 0
    total_net = 0
    if not qs.exists():
        return 0, 0, 0
    field_names = {f.name for f in Sale._meta.get_fields()}
    try:
        if 'cash_amount' in field_names and 'mpesa_amount' in field_names:
            agg = qs.aggregate(cash=Sum('cash_amount'), mpesa=Sum('mpesa_amount'), net=Sum('net_amount'))
            total_cash = agg['cash'] or 0
            total_mpesa = agg['mpesa'] or 0
            total_net = agg['net'] or 0
        elif 'payment_method' in field_names:
            agg_cash = qs.filter(Q(payment_method__iexact='cash') | Q(payment_method__iexact='CASH')).aggregate(total=Sum('net_amount'))['total'] or 0
            agg_mpesa = qs.filter(
                Q(payment_method__iexact='mpesa') | Q(payment_method__iexact='M-PESA') |
                Q(payment_method__iexact='m-pesa') | Q(payment_method__iexact='M-Pesa')
            ).aggregate(total=Sum('net_amount'))['total'] or 0
            agg_net = qs.aggregate(total=Sum('net_amount'))['total'] or 0
            total_cash = agg_cash
            total_mpesa = agg_mpesa
            total_net = agg_net
        else:
            total_net = qs.aggregate(total=Sum('net_amount'))['total'] or 0
            total_cash = total_net
            total_mpesa = 0
    except Exception:
        total_net = qs.aggregate(total=Sum('net_amount'))['total'] or 0
        total_cash = total_net
        total_mpesa = 0
    return total_cash, total_mpesa, total_net


@login_required
def epa_dashboard(request):
    effective_role = getattr(request.user, 'role', '')

    try:
        from apps.companies.context_processors import _get_effective_company
        _ec = _get_effective_company(request)
        if _ec:
            _mm = request.user.memberships.filter(
                company_id=_ec.id, is_active=True
            ).select_related('company').first()
            if _mm and _mm.role:
                effective_role = _mm.role
    except Exception:
        pass

    if effective_role == 'company_cashier':
        return redirect('epa_shop:epa-pos')

    if effective_role == 'customer':
        return redirect('customers:dashboard')

    company, is_viewing_company = get_active_company(request)

    if not is_viewing_company and request.user.is_authenticated and company:
        m = request.user.memberships.filter(
            company_id=company.id, is_active=True
        ).first()
        if m and m.role:
            effective_role = m.role
            request.user.role = m.role

    if effective_role == 'company_cashier' and not is_viewing_company:
        return redirect('epa_shop:epa-pos')

    if not company:
        if effective_role == 'super_admin':
            messages.info(request, 'Please select a company to view.')
            return redirect('/api/support/select/')
        if not getattr(request.user, 'company', None):
            messages.warning(request, 'You are not assigned to any company.')
            return redirect('/dashboard/')
        company = request.user.company

    if not is_viewing_company:
        if not company.business_type or 'epa' not in company.business_type.name.lower():
            messages.warning(request, 'Your company is not an EPA Shop.')
            return redirect('companies:company-list')

    user = request.user

    # ------------------------------------------------------------
    # RECENT STOCK MOVEMENTS
    # ------------------------------------------------------------
    recent_movements = []
    try:
        from .models import StockMovement
        recent_movements = list(
            StockMovement.objects.filter(company=company)
            .select_related('performed_by', 'content_type')
            .order_by('-created_at')[:10]
        )
    except Exception:
        recent_movements = []

    # ------------------------------------------------------------
    # EPA DASHBOARD LOCK GATE
    # ------------------------------------------------------------
    if effective_role in DASHBOARD_LOCK_ROLES and not is_viewing_company:
        has_pin = bool(getattr(user, 'dashboard_pin', None))
        unlocked = bool(request.session.get('dashboard_unlocked', False))

        if not has_pin or not unlocked:
            return render(request, 'epa_shop/dashboard_locked.html', {
                'has_pin': has_pin,
                'user': user,
                'company': company,
                'current_company': company,
                'login_background_url': getattr(company, 'login_background_url', None),
                'site_logo_url': getattr(company, 'logo_url', None),
            })

    if is_viewing_company and effective_role == 'super_admin':
        is_admin = True
        user_branch = None
    else:
        is_admin = (
            user.is_company_admin
            or user.is_company_manager
            or user.is_super_admin
            or user.is_superuser
            or user.is_staff
        )
        user_branch = user.branch if not is_admin else None

    electronics = Electronic.objects.filter(company=company)
    smartphones = Smartphone.objects.filter(company=company)
    featurephones = FeaturePhone.objects.filter(company=company)
    accessories = Accessory.objects.filter(company=company)

    electronics_count = electronics.count()
    smartphones_count = smartphones.count()
    featurephones_count = featurephones.count()
    phones_count = smartphones_count + featurephones_count
    accessories_count = accessories.count()
    total_products = electronics_count + phones_count + accessories_count

    total_units = Unit.objects.filter(
        Q(smartphone__company=company)
        | Q(featurephone__company=company)
        | Q(electronic__company=company)
    )
    total_unit_items = total_units.count()

    phones_unit_count = Unit.objects.filter(
        Q(smartphone__company=company) | Q(featurephone__company=company)
    ).count()
    electronics_unit_count = Unit.objects.filter(electronic__company=company).count()

    total_smartphone_stock = smartphones.aggregate(total=Sum('total_quantity_in_stock'))['total'] or 0
    total_featurephone_stock = featurephones.aggregate(total=Sum('total_quantity_in_stock'))['total'] or 0
    total_phone_stock = total_smartphone_stock + total_featurephone_stock
    total_electronic_stock = electronics.aggregate(total=Sum('total_quantity_in_stock'))['total'] or 0
    total_accessory_stock = accessories.aggregate(total=Sum('total_quantity_in_stock'))['total'] or 0
    total_stock_items = total_phone_stock + total_electronic_stock + total_accessory_stock
    accessories_unit_count = total_accessory_stock

    # ------------------------------------------------------------
    # ACTIVE SALES
    # ------------------------------------------------------------
    sales = get_active_sales(company)

    if not is_viewing_company:
        if effective_role == 'company_agent':
            sales = sales.filter(sold_by=user)
        elif effective_role == 'company_cashier':
            if user_branch:
                sales = sales.filter(branch=user_branch)
        elif not is_admin and user_branch:
            sales = sales.filter(branch=user_branch)

    total_sales = sales.count()
    total_revenue = sales.aggregate(total=Sum('net_amount'))['total'] or 0

    smartphone_ct = ContentType.objects.get_for_model(Smartphone)
    featurephone_ct = ContentType.objects.get_for_model(FeaturePhone)
    electronic_ct = ContentType.objects.get_for_model(Electronic)
    accessory_ct = ContentType.objects.get_for_model(Accessory)

    phones_revenue = (
        SaleItem.objects.filter(sale__in=sales, content_type=smartphone_ct)
        .aggregate(total=Sum('total_price'))['total'] or 0
    ) + (
        SaleItem.objects.filter(sale__in=sales, content_type=featurephone_ct)
        .aggregate(total=Sum('total_price'))['total'] or 0
    )

    electronics_revenue = SaleItem.objects.filter(
        sale__in=sales, content_type=electronic_ct
    ).aggregate(total=Sum('total_price'))['total'] or 0

    accessories_revenue = SaleItem.objects.filter(
        sale__in=sales, content_type=accessory_ct
    ).aggregate(total=Sum('total_price'))['total'] or 0

    total_cash, total_mpesa, total_net = _payment_totals(sales)

    if effective_role == 'company_agent' and not is_viewing_company:
        agent_cash, agent_mpesa, agent_net = _payment_totals(sales)
    else:
        agent_cash, agent_mpesa, agent_net = total_cash, total_mpesa, total_net

    today = timezone.localtime(timezone.now()).date()

    today_qs = sales.filter(sale_date__date=today)
    today_cash, today_mpesa, today_net = _payment_totals(today_qs)
    today_count = today_qs.count()
    today_revenue = today_qs.aggregate(total=Sum('net_amount'))['total'] or 0

    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    week_sales = sales.filter(
        sale_date__date__gte=week_start,
        sale_date__date__lte=min(week_end, today),
    )
    week_count = week_sales.count()
    week_revenue = week_sales.aggregate(total=Sum('net_amount'))['total'] or 0
    week_cash, week_mpesa, _ = _payment_totals(week_sales)

    last_week_start = week_start - timedelta(days=7)
    last_week_end = week_start - timedelta(days=1)
    last_week_sales = sales.filter(
        sale_date__date__gte=last_week_start,
        sale_date__date__lte=last_week_end,
    )
    last_week_count = last_week_sales.count()
    last_week_revenue = last_week_sales.aggregate(total=Sum('net_amount'))['total'] or 0

    month_start = today.replace(day=1)
    if today.month == 12:
        month_end = date(today.year + 1, 1, 1) - timedelta(days=1)
    else:
        month_end = date(today.year, today.month + 1, 1) - timedelta(days=1)

    month_sales = sales.filter(
        sale_date__date__gte=month_start,
        sale_date__date__lte=min(month_end, today),
    )
    month_count = month_sales.count()
    month_revenue = month_sales.aggregate(total=Sum('net_amount'))['total'] or 0
    month_cash, month_mpesa, _ = _payment_totals(month_sales)

    low_stock_products = []
    for item in electronics.filter(total_quantity_in_stock__lte=5)[:5]:
        low_stock_products.append({
            'name': item.display_name,
            'quantity': item.total_quantity_in_stock,
            'type': 'Electronic',
            'branch': 'N/A',
        })
    for item in smartphones.filter(total_quantity_in_stock__lte=5)[:5]:
        low_stock_products.append({
            'name': item.display_name,
            'quantity': item.total_quantity_in_stock,
            'type': 'Smartphone',
            'branch': 'N/A',
        })
    for item in featurephones.filter(total_quantity_in_stock__lte=5)[:5]:
        low_stock_products.append({
            'name': item.display_name,
            'quantity': item.total_quantity_in_stock,
            'type': 'Feature Phone',
            'branch': 'N/A',
        })
    for item in accessories.filter(total_quantity_in_stock__lte=5)[:5]:
        low_stock_products.append({
            'name': item.display_name,
            'quantity': item.total_quantity_in_stock,
            'type': 'Accessory',
            'branch': 'N/A',
        })

    recent_sales = sales.select_related('branch', 'sold_by').order_by('-sale_date')[:10]

    if effective_role == 'company_agent' and not is_viewing_company:
        owner = Owner.objects.filter(company=company, phone=user.phone).first()
        if owner:
            agent_units = Unit.objects.filter(owner=owner)
            agent_units_count = agent_units.count()
            agent_available_units = agent_units.filter(status='available').count()
            agent_sold_units = agent_units.filter(status='sold').count()
        else:
            agent_units_count = 0
            agent_available_units = 0
            agent_sold_units = 0
    else:
        agent_units_count = 0
        agent_available_units = 0
        agent_sold_units = 0

    top_products = []
    try:
        top_products = SaleItem.objects.filter(
            sale__in=sales
        ).values('item_name').annotate(
            total_sold=Sum('quantity')
        ).order_by('-total_sold')[:5]
    except Exception:
        pass

    stats = {
        'total_products': total_products,
        'electronics': electronics_count,
        'phones': phones_count,
        'smartphones': smartphones_count,
        'featurephones': featurephones_count,
        'accessories': accessories_count,
        'total_unit_items': total_unit_items,
        'total_stock_items': total_stock_items,
        'total_sales': total_sales,
        'total_revenue': total_revenue,
        'today_sales': today_count,
        'today_revenue': today_revenue,
        'week_sales': week_count,
        'week_revenue': week_revenue,
        'month_sales': month_count,
        'month_revenue': month_revenue,
        'low_stock': len(low_stock_products),
        'last_week_sales': last_week_count,
        'last_week_revenue': last_week_revenue,
        'agent_units': agent_units_count,
        'agent_available': agent_available_units,
        'agent_sold': agent_sold_units,
        'phones_unit_count': phones_unit_count,
        'electronics_unit_count': electronics_unit_count,
        'accessories_unit_count': accessories_unit_count,
        'phones_revenue': phones_revenue,
        'electronics_revenue': electronics_revenue,
        'accessories_revenue': accessories_revenue,
        'total_cash': total_cash,
        'total_mpesa': total_mpesa,
        'total_net': total_net,
        'agent_cash': agent_cash,
        'agent_mpesa': agent_mpesa,
        'agent_net': agent_net,
        'today_cash': today_cash,
        'today_mpesa': today_mpesa,
        'week_cash': week_cash,
        'week_mpesa': week_mpesa,
        'month_cash': month_cash,
        'month_mpesa': month_mpesa,
    }

    context = {
        'company': company,
        'business_type': company.business_type,
        'stats': stats,
        'recent_sales': recent_sales,
        'recent_movements': recent_movements,
        'low_stock_products': low_stock_products[:5],
        'top_products': top_products,
        'is_admin': is_admin,
        'is_viewing_company': is_viewing_company,
        'support_mode': is_viewing_company,
        'user_role': effective_role,
        'user_branch': user_branch,
        'is_super_admin': effective_role == 'super_admin',
        'today': today,
        'week_start': week_start,
        'week_end': week_end,
        'month_start': month_start,
        'month_end': month_end,
        'page_title': f'EPA Dashboard - {company.name}' if is_viewing_company else 'EPA Dashboard',
        'page_subtitle': f'Welcome back, {user.get_full_name() or user.username}!',
        'agent_cash': agent_cash,
        'agent_mpesa': agent_mpesa,
        'agent_net': agent_net,
        'total_cash': total_cash,
        'total_mpesa': total_mpesa,
        'total_net': total_net,
        'today_cash': today_cash,
        'today_mpesa': today_mpesa,
        'week_cash': week_cash,
        'week_mpesa': week_mpesa,
        'month_cash': month_cash,
        'month_mpesa': month_mpesa,
        'cash_total': total_cash,
        'mpesa_total': total_mpesa,
        'cash': total_cash,
        'mpesa': total_mpesa,
    }

    return render(request, 'epa_shop/dashboard.html', context)


# ============================================
# DASHBOARD PIN / LOCK ACTION VIEWS
# ============================================

@login_required
@require_POST
@csrf_exempt
def set_dashboard_pin_action(request):
    """Saves the new PIN (first-time setup) and unlocks the session."""
    try:
        data = json.loads(request.body)
        pin = data.get('pin', '').strip()
        if len(pin) != 4 or not pin.isdigit():
            return JsonResponse(
                {'success': False, 'error': 'PIN must be exactly 4 digits.'},
                status=400,
            )

        request.user.set_dashboard_pin(pin)
        request.session['dashboard_unlocked'] = True
        request.session['just_unlocked'] = True
        request.session.modified = True
        request.session.save()
        return JsonResponse({'success': True})
    except Exception as e:
        logger.exception("set_dashboard_pin_action failed")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
@require_POST
@csrf_exempt
def dashboard_unlock_action(request):
    """Verifies the PIN and marks the session unlocked."""
    try:
        data = json.loads(request.body)
        pin = data.get('pin', '').strip()

        if request.user.check_dashboard_pin(pin):
            request.session['dashboard_unlocked'] = True
            request.session['just_unlocked'] = True
            request.session.modified = True
            request.session.save()
            return JsonResponse({'success': True})
        else:
            return JsonResponse({'success': False, 'error': 'Invalid PIN.'}, status=401)
    except Exception as e:
        logger.exception("dashboard_unlock_action failed")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
@require_POST
@csrf_exempt
def dashboard_lock_action(request):
    """Locks the dashboard. Called by the LOCK button and on navigation away."""
    request.session['dashboard_unlocked'] = False
    request.session.pop('just_unlocked', None)
    request.session.modified = True
    request.session.save()
    logger.info("Dashboard locked for user %s", request.user.username)
    return JsonResponse({'success': True})


@login_required
@require_POST
@csrf_exempt
def dashboard_clear_pin_action(request):
    """Clears the user's dashboard PIN so they can set a new one."""
    request.user.dashboard_pin = None
    request.user.save(update_fields=['dashboard_pin'])
    request.session['dashboard_unlocked'] = False
    request.session.pop('just_unlocked', None)
    request.session.modified = True
    request.session.save()
    return JsonResponse({'success': True})