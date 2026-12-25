# apps/accounts/super_dashboard.py  (or wherever this view lives)

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.accounts.models import User
from apps.companies.models import Company
from apps.plans.models import Plan, Subscription


# ============================================================
# MRR NORMALIZATION HELPER
# ============================================================

def _monthly_amount(sub):
    """
    Monthly-normalized price for a subscription:
      - monthly   → custom_price
      - yearly    → custom_price / 12
      - lifetime  → 0 (no recurring revenue)
      - anything else → custom_price
    Falls back to 0 when custom_price is missing.
    """
    price = float(sub.effective_price or 0)
    cycle = (getattr(getattr(sub, 'plan', None), 'billing_cycle', '') or '').lower()

    if cycle == 'monthly':
        return price
    if cycle == 'yearly':
        return price / 12
    if cycle == 'lifetime':
        return 0.0
    return price


@login_required
def super_admin_dashboard(request):
    """
    Super admin dashboard — platform-level view only.

    Shows YOUR business metrics:
      - How many tenants you have
      - How much YOU earn monthly (MRR) — from Subscription.custom_price
      - Renewals coming up
      - Growth trends
    """
    if request.user.role != 'super_admin' and not request.user.is_superuser:
        messages.warning(request, 'Access denied.')
        return redirect('/dashboard/')

    now = timezone.now()
    thirty_days_ago = now - timedelta(days=30)
    seven_days_from_now = now + timedelta(days=7)

    # ============================================
    # TOP-LEVEL KPIs
    # ============================================
    total_companies = Company.objects.count()
    active_companies = Company.objects.filter(is_active=True, status='active').count()
    suspended_companies = Company.objects.filter(status='suspended').count()

    total_users = User.objects.filter(is_active=True).count()
    new_users_30d = User.objects.filter(created_at__gte=thirty_days_ago).count()

    # ============================================
    # SUBSCRIPTION HEALTH
    # ============================================
    active_subs = Subscription.objects.filter(
        status='active',
        end_date__gt=now,
    ).select_related('company', 'plan')

    expiring_soon = Subscription.objects.filter(
        status='active',
        end_date__gte=now,
        end_date__lte=seven_days_from_now,
    ).select_related('company', 'plan')

    expired_subs = Subscription.objects.filter(
        Q(status='expired') |
        Q(status='active', end_date__lt=now)
    )

    # ============================================
    # MONTHLY RECURRING REVENUE (MRR)
    # ============================================
    # Price comes from Subscription.custom_price (per-tenant). Free-plan
    # subscriptions contribute 0.
    mrr = 0.0
    mrr_by_plan = {}

    for sub in active_subs:
        monthly_amount = _monthly_amount(sub)
        if monthly_amount <= 0:
            continue

        mrr += monthly_amount

        plan = sub.plan
        plan_name = plan.display_name if plan else 'Unknown'

        if plan_name not in mrr_by_plan:
            mrr_by_plan[plan_name] = {
                'plan': plan,
                'companies': 0,
                'monthly_total': 0.0,
            }
        mrr_by_plan[plan_name]['companies'] += 1
        mrr_by_plan[plan_name]['monthly_total'] += monthly_amount

    yearly_forecast = mrr * 12
    arpc = (mrr / active_companies) if active_companies else 0.0

    # ============================================
    # RECENT COMPANIES
    # ============================================
    recent_companies = (
        Company.objects
        .select_related('business_type', 'plan')
        .order_by('-created_at')[:5]
    )

    # ============================================
    # COMPANIES EXPIRING SOON
    # ============================================
    attention_companies = []
    for sub in expiring_soon.order_by('end_date')[:5]:
        days_left = (sub.end_date - now).days if sub.end_date else None
        attention_companies.append({
            'company': sub.company,
            'plan': sub.plan,
            'days_left': days_left,
            'end_date': sub.end_date,
            'renewal_amount': float(sub.effective_price or 0),
        })

    # ============================================
    # PLAN DISTRIBUTION
    # ============================================
    plan_distribution = []
    for plan in Plan.objects.filter(is_active=True).order_by('order'):
        count = Company.objects.filter(plan=plan, is_active=True).count()
        plan_distribution.append({
            'plan': plan,
            'count': count,
            'mrr': mrr_by_plan.get(plan.display_name, {}).get('monthly_total', 0),
        })

    # ============================================
    # BUSINESS TYPE BREAKDOWN
    # ============================================
    business_type_breakdown = (
        Company.objects
        .values('business_type__name')
        .annotate(count=Count('id'))
        .order_by('-count')[:6]
    )

    # ============================================
    # RECENT SIGNUPS
    # ============================================
    recent_signups = (
        Company.objects
        .filter(created_at__gte=thirty_days_ago)
        .select_related('business_type', 'plan')
        .order_by('-created_at')[:5]
    )

    # ============================================
    # PLATFORM HEALTH
    # ============================================
    health = {
        'active_rate': round((active_companies / total_companies * 100), 1) if total_companies else 0,
        'suspended_rate': round((suspended_companies / total_companies * 100), 1) if total_companies else 0,
        'growth_rate_30d': new_users_30d,
        'arpc': round(arpc, 2),
    }

    context = {
        'stats': {
            'total_companies': total_companies,
            'active_companies': active_companies,
            'suspended_companies': suspended_companies,
            'total_users': total_users,
            'new_users_30d': new_users_30d,

            'active_subscriptions': active_subs.count(),
            'expiring_soon': expiring_soon.count(),
            'expired_subscriptions': expired_subs.count(),

            'mrr': round(mrr, 2),
            'yearly_forecast': round(yearly_forecast, 2),
            'arpc': round(arpc, 2),
        },
        'mrr_by_plan': list(mrr_by_plan.values()),
        'recent_companies': recent_companies,
        'recent_signups': recent_signups,
        'attention_companies': attention_companies,
        'plan_distribution': plan_distribution,
        'business_type_breakdown': business_type_breakdown,
        'health': health,
    }
    return render(request, 'superadmin/super_dashboard.html', context)