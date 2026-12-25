from datetime import datetime, timedelta

from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.shortcuts import render
from django.utils import timezone

from apps.companies.models import Company
from apps.plans.models import Plan, Subscription

User = get_user_model()


# ============================================================
# Monthly-normalized revenue helper (matches dashboard MRR)
# ============================================================

def _monthly_revenue_of(sub):
    """
    Monthly-normalized revenue for a single subscription:
      - daily     -> custom_price * 30
      - monthly   -> custom_price
      - yearly    -> custom_price / 12
      - lifetime  -> 0 (no recurring revenue)
      - other     -> custom_price
    Falls back to 0 when custom_price is missing.
    """
    price = float(sub.effective_price or 0)
    cycle = (getattr(getattr(sub, 'plan', None), 'billing_cycle', '') or '').lower()

    if cycle == 'daily':
        return price * 30
    if cycle == 'monthly':
        return price
    if cycle == 'yearly':
        return price / 12
    if cycle == 'lifetime':
        return 0.0
    return price


# ============================================================
# Reports dashboard
# ============================================================

@login_required
@staff_member_required
def reports_dashboard(request):
    """Main reports dashboard — subscription MRR, tenants, users, storage."""

    # ---------- Date range ----------
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    period = request.GET.get('period', 'month')  # month, quarter, year

    if not start_date or not end_date:
        today = timezone.now().date()
        if period == 'month':
            start_date = today.replace(day=1).strftime('%Y-%m-%d')
            end_date = today.strftime('%Y-%m-%d')
        elif period == 'quarter':
            quarter_month = ((today.month - 1) // 3) * 3 + 1
            start_date = today.replace(month=quarter_month, day=1).strftime('%Y-%m-%d')
            end_date = today.strftime('%Y-%m-%d')
        elif period == 'year':
            start_date = today.replace(month=1, day=1).strftime('%Y-%m-%d')
            end_date = today.strftime('%Y-%m-%d')

    start_datetime = timezone.make_aware(datetime.strptime(start_date, '%Y-%m-%d'))
    end_datetime = timezone.make_aware(
        datetime.strptime(end_date, '%Y-%m-%d') + timedelta(days=1)
    )

    # ============================================
    # COMPANY REPORTS
    # ============================================
    total_companies = Company.objects.count()
    active_companies = Company.objects.filter(is_active=True).count()
    inactive_companies = total_companies - active_companies

    # Companies grouped by plan kind (use plan__plan_kind for human-readable grouping)
    companies_by_plan = list(
        Company.objects
        .values('plan__plan_kind')
        .annotate(count=Count('id'))
        .order_by('-count')
    )

    companies_by_business = list(
        Company.objects
        .values('business_type__name')
        .annotate(count=Count('id'))
        .order_by('-count')
    )

    # ============================================
    # USER REPORTS
    # ============================================
    total_users = User.objects.count()
    active_users = User.objects.filter(is_active=True).count()

    users_by_role = list(
        User.objects
        .values('role')
        .annotate(count=Count('id'))
        .order_by('-count')
    )

    users_by_company = list(
        User.objects
        .values('company__name')
        .annotate(count=Count('id'))
        .order_by('-count')
    )

    # ============================================
    # SUBSCRIPTION REPORTS
    # ============================================
    total_subscriptions = Subscription.objects.count()
    active_subscriptions = Subscription.objects.filter(status='active').count()

    thirty_days_from_now = timezone.now() + timedelta(days=30)

    expiring_subscriptions = Subscription.objects.filter(
        end_date__lte=thirty_days_from_now,
        end_date__gte=timezone.now(),
        status='active',
    ).count()

    expired_subscriptions = Subscription.objects.filter(
        end_date__lt=timezone.now(),
        status='active',
    ).count()

    # ============================================
    # REVENUE REPORTS (selected period) — from custom_price
    # ============================================
    period_subscriptions = (
        Subscription.objects
        .filter(start_date__gte=start_datetime, start_date__lte=end_datetime)
        .select_related('plan')
    )

    # Per-tenant custom_price, monthly-normalized
    total_revenue = 0.0
    revenue_by_plan_map = {}

    for sub in period_subscriptions:
        amount = _monthly_revenue_of(sub)
        if amount <= 0:
            continue
        total_revenue += amount

        plan = sub.plan
        key = plan.display_name if plan else 'Unknown'

        if key not in revenue_by_plan_map:
            revenue_by_plan_map[key] = {
                'plan__display_name': key,
                'total': 0.0,
                'count': 0,
            }
        revenue_by_plan_map[key]['total'] += amount
        revenue_by_plan_map[key]['count'] += 1

    revenue_by_plan = sorted(
        revenue_by_plan_map.values(),
        key=lambda r: r['total'],
        reverse=True,
    )

    # Monthly revenue series (bucket per month inside the range)
    monthly_revenue = []
    current_month = start_datetime
    while current_month <= end_datetime:
        month_start = current_month
        if current_month.month == 12:
            next_month = current_month.replace(year=current_month.year + 1, month=1)
        else:
            next_month = current_month.replace(month=current_month.month + 1)

        month_subs = (
            Subscription.objects
            .filter(start_date__gte=month_start, start_date__lt=next_month)
            .select_related('plan')
        )

        bucket_total = 0.0
        bucket_count = 0
        for sub in month_subs:
            bucket_total += _monthly_revenue_of(sub)
            bucket_count += 1

        monthly_revenue.append({
            'month': current_month.strftime('%B %Y'),
            'revenue': float(bucket_total),
            'count': bucket_count,
        })
        current_month = next_month

    # ============================================
    # STORAGE REPORTS (from Plan.max_storage — GB)
    # ============================================
    # Note: Plan.max_storage is "Storage in GB" per the model help_text.
    # The old code used fake 'GB' values keyed off plan name; now read from Plan.
    total_storage_used = 0    # no live measurement; keep 0 or set your own
    total_storage_limit = 0

    for company in (
        Company.objects
        .select_related('plan')
        .filter(is_active=True)
    ):
        plan = company.plan
        if not plan:
            total_storage_limit += 100
            continue

        # max_storage on Plan is in GB — scale by 1024 to report in MB if you want
        gb = int(plan.max_storage or 0)
        total_storage_limit += gb * 1024  # MB

    total_storage_used = 0  # set a real figure if you track usage

    storage_percentage = (
        round((total_storage_used / total_storage_limit) * 100, 1)
        if total_storage_limit > 0 else 0
    )

    # ============================================
    # EXPIRING COMPANIES (via latest active subscription)
    # ============================================
    expiring_subscriptions_qs = (
        Subscription.objects
        .filter(
            status='active',
            end_date__lte=thirty_days_from_now,
            end_date__gte=timezone.now(),
        )
        .select_related('company', 'plan')
        .order_by('end_date')[:10]
    )

    expiring_companies = [sub.company for sub in expiring_subscriptions_qs if sub.company]

    # ============================================
    # CONTEXT
    # ============================================
    context = {
        # Company stats
        'total_companies': total_companies,
        'active_companies': active_companies,
        'inactive_companies': inactive_companies,
        'companies_by_plan': companies_by_plan,
        'companies_by_business': companies_by_business,

        # User stats
        'total_users': total_users,
        'active_users': active_users,
        'users_by_role': users_by_role,
        'users_by_company': users_by_company,

        # Subscription stats
        'total_subscriptions': total_subscriptions,
        'active_subscriptions': active_subscriptions,
        'expiring_subscriptions': expiring_subscriptions,
        'expired_subscriptions': expired_subscriptions,

        # Revenue stats
        'total_revenue': round(total_revenue, 2),
        'revenue_by_plan': revenue_by_plan,
        'monthly_revenue': monthly_revenue,

        # Storage stats
        'total_storage_used': total_storage_used,
        'total_storage_limit': total_storage_limit,
        'storage_percentage': storage_percentage,

        # Expiring companies
        'expiring_companies': expiring_companies,

        # Date range
        'start_date': start_date,
        'end_date': end_date,
        'period': period,

        'page_title': 'Reports',
        'page_subtitle': 'Company & Analytics Reports',
    }

    return render(request, 'superadmin/reports_dashboard.html', context)