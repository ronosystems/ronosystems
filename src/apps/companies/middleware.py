# apps/companies/middleware.py

import re

from django.conf import settings
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch
from django.contrib import messages

from apps.accounts.models import Membership
from apps.companies.models import Company


# ============================================================
# CONSTANTS
# ============================================================
BYPASS_DOMAIN_PREFIXES = (
    '/payments/',
    '/mpesa/',
    '/admin/',
    '/static/',
    '/media/',
    '/api/support/',
    '/subscription-expired/',
    '/plans/',
)

PLATFORM_HOSTS = frozenset({
    'ronosystems.com',
    'www.ronosystems.com',
    'ronosystems.onrender.com',
    'www.ronosystems.onrender.com',
    'localhost',
    '127.0.0.1',
})

PLATFORM_ROOTS = (
    'ronosystems.com',
    'ronosystems.onrender.com',
    'localhost',
    'vercel.app',
)

# Runtime CSRF cache
_RUNTIME_TRUSTED_ORIGINS = set()


def _trust_csrf_origin(origin: str) -> None:
    if origin in _RUNTIME_TRUSTED_ORIGINS:
        return
    try:
        if origin not in settings.CSRF_TRUSTED_ORIGINS:
            settings.CSRF_TRUSTED_ORIGINS.append(origin)
    except Exception:
        pass
    _RUNTIME_TRUSTED_ORIGINS.add(origin)


# ============================================================
# TENANT RESOLVER (the ONLY TenantMiddleware)
# ============================================================
class TenantMiddleware:
    """
    Resolves request.company / request.tenant from the Host header.
    Runs FIRST. Also enforces per-tenant membership access.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = request.get_host().split(':')[0].lower()

        # Defaults — always set so downstream middleware/views don't crash
        request.tenant = None
        request.company = None
        request.tenant_company = None
        request.current_company = None

        # Bypass 1 — paths that never resolve a tenant
        if any(request.path_info.startswith(p) for p in BYPASS_DOMAIN_PREFIXES):
            return self.get_response(request)

        # Bypass 2 — platform's own hosts (ronosystems.com, localhost, etc.)
        if host in PLATFORM_HOSTS or host.endswith('.vercel.app') or 'vercel.app' in host:
            return self.get_response(request)

        # ---------- Resolve company by domain / subdomain ----------
        is_local_test = host.endswith('.localhost')
        lookup_host = host.replace('.localhost', '') if is_local_test else host

        company = Company.find_by_domain(
            lookup_host, require_verified=not is_local_test,
        )

        # Fallback 1: local dev subdomain (shop.localhost)
        if company is None and is_local_test:
            company = (
                Company.objects.filter(subdomain=lookup_host, is_active=True).first()
                or Company.objects.filter(name__iexact=lookup_host, is_active=True).first()
            )

        # Fallback 2: platform subdomain (chama.ronosystems.com)
        if company is None and not is_local_test:
            for root in PLATFORM_ROOTS:
                if root == 'localhost':
                    continue
                suffix = '.' + root
                if lookup_host.endswith(suffix):
                    sub = lookup_host[:-len(suffix)].split('.')[0]
                    company = Company.objects.filter(subdomain=sub, is_active=True).first()
                    if company:
                        break

        # No company → 404 (except auth paths on unknown domains)
        if company is None:
            if request.path_info.startswith('/auth/') or request.path_info.startswith('/accounts/'):
                return self.get_response(request)
            raise Http404(f"No company registered for this domain: {host}")

        # ---------- Attach tenant to request ----------
        request.tenant = company
        request.company = company
        request.tenant_company = company
        request.current_company = company
        try:
            request.session['current_tenant_id'] = company.id
        except Exception:
            pass

        # Trust CSRF for this host
        _trust_csrf_origin(f"https://{host}")
        _trust_csrf_origin(f"http://{host}")

        # ---------- Membership enforcement ----------
        user = getattr(request, 'user', None)
        if user and user.is_authenticated and not user.is_superuser:
            # Support mode bypass
            if request.session.get('support_mode'):
                return self.get_response(request)

            has_access = Membership.objects.filter(
                user=user, company=company, is_active=True,
            ).exists()

            if not has_access:
                legacy_company = getattr(user, 'company', None)
                if legacy_company and legacy_company.id == company.id:
                    has_access = True

            if not has_access:
                allowed_paths = ['/accounts/', '/auth/', '/no-access/']
                if any(request.path_info.startswith(p) for p in allowed_paths):
                    return self.get_response(request)

                return render(request, 'account/no_access.html', {
                    'company_name': company.display_name if hasattr(company, 'display_name') else company.name
                }, status=403)

        return self.get_response(request)


# Alias for older settings
CustomDomainMiddleware = TenantMiddleware


# ============================================================
# ACTIVE MEMBERSHIP
# ============================================================
class ActiveMembershipMiddleware:
    """
    Resolves request.membership for the current user and fills
    request.company / request.tenant from the user's membership when
    TenantMiddleware skipped resolution (platform hosts like
    ronosystems.com or localhost).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not hasattr(request, 'membership'):
            request.membership = None

        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return self.get_response(request)

        membership = getattr(request, 'membership', None)

        # Session
        if membership is None:
            mid = request.session.get('active_membership_id')
            if mid:
                membership = (
                    Membership.objects
                    .select_related('company', 'branch')
                    .filter(pk=mid, user=user, is_active=True)
                    .first()
                )

        # Tenant match
        if membership is None and getattr(request, 'company', None):
            try:
                membership = user.get_membership_for_company(request.company)
            except Exception:
                membership = None

        # Primary
        if membership is None:
            try:
                membership = user.get_primary_membership()
            except Exception:
                membership = None

        request.membership = membership

        # Derive request.company if tenant middleware skipped resolution
        if getattr(request, 'company', None) is None:
            derived = None
            if membership is not None:
                derived = getattr(membership, 'company', None)
            if derived is None:
                derived = getattr(user, 'company', None)
            if derived is not None:
                request.company = derived
                request.tenant = derived
                request.tenant_company = derived
                request.current_company = derived

        return self.get_response(request)


# ============================================================
# SUBSCRIPTION EXPIRY — HARD LOCK
# ============================================================
class SubscriptionExpiryMiddleware:
    """
    Hard-locks the entire app when a company subscription is expired.

    When expired, ONLY these paths are allowed through:
      - /accounts/*, /auth/*, /admin/*          (login/logout/admin)
      - /static/*, /media/*                     (assets)
      - /payments/*, /plans/*, /mpesa/*         (callbacks & plan info)
      - /api/support/*                          (support endpoints)
      - /subscription-expired/                  (locked landing page)
      - /companies/my-subscription/             (view plan + history)
      - /companies/<id>/payments/               (renew + pay)

    Everything else → 302 → /subscription-expired/.
    """

    ALLOWED_PREFIXES = (
        '/accounts/',
        '/auth/',
        '/admin/',
        '/static/',
        '/media/',
        '/payments/',
        '/plans/',
        '/mpesa/',
        '/api/support/',
        '/subscription-expired/',
        '/companies/my-subscription',
    )

    ALLOWED_PAYMENTS_RE = re.compile(r'^/companies/\d+/payments/?')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info

        # 1. Allow known-allowed paths
        if any(path.startswith(p) for p in self.ALLOWED_PREFIXES):
            return self.get_response(request)
        if self.ALLOWED_PAYMENTS_RE.match(path):
            return self.get_response(request)

        # 2. Unauthenticated → let auth middleware handle
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return self.get_response(request)

        # 3. Super-admin bypass
        if user.is_superuser:
            return self.get_response(request)

        # 4. Find company
        company = (
            getattr(request, 'tenant', None)
            or getattr(request, 'company', None)
            or getattr(request, 'tenant_company', None)
            or getattr(user, 'company', None)
        )
        if company is None:
            membership = getattr(request, 'membership', None)
            if membership is not None:
                company = getattr(membership, 'company', None)
        if company is None:
            return self.get_response(request)

        # 5. Expiry check — block everything else
        try:
            allowed, reason = company.can_access_system()
        except Exception:
            return self.get_response(request)

        if not allowed:
            try:
                company.mark_subscription_expired()
            except Exception:
                pass
            try:
                messages.error(
                    request,
                    "Your subscription has expired. Please renew to regain access.",
                )
            except Exception:
                pass
            try:
                return redirect('subscription-expired')
            except NoReverseMatch:
                return redirect('/subscription-expired/')

        return self.get_response(request)