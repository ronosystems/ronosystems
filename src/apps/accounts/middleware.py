import time
from django.conf import settings
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse
from django.contrib.auth.views import redirect_to_login
from django.urls import resolve, Resolver404
from datetime import timedelta
from django.utils import timezone




PUBLIC_PREFIXES = (
    '/auth/',
    '/admin/',
    '/api/',
    '/accounts/',
    '/customers/register/',  
    '/static/',
    '/media/',
    '/subscription-expired/',
    '/payments/',
    '/plans/',
    '/contact/', '/about/', '/features/', '/pricing/',
    '/companies/apply/', 
    '/manifest.json', '/sw.js', '/favicon.ico',
    '/epa_shop/pos/api/cashier-login/',
)

PUBLIC_PATHS = (
    '/',
)

class LoginRequiredMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            path = request.path_info
            if path in PUBLIC_PATHS:
                return self.get_response(request)
            if not any(path.startswith(p) for p in PUBLIC_PREFIXES):
                try:
                    resolve(path)
                    return redirect_to_login(request.get_full_path())
                except Resolver404:
                    pass
        return self.get_response(request)


class InactivityLogoutMiddleware:
    """
    Logs out a user after a period of inactivity.
    - Admins/Managers: Standard timeout (e.g., 30 minutes)
    - Cashiers/Staff: 30 Days (to support offline POS mode)
    """

    def __init__(self, get_response):
        self.get_response = get_response
        # Default timeout for admins
        self.default_timeout = getattr(settings, 'INACTIVITY_TIMEOUT_SECONDS', 1800)
        # 30 days for POS roles
        self.pos_timeout = 60 * 60 * 24 * 30

    def __call__(self, request):
        if request.user.is_authenticated:
            now = time.time()
            
            # ====================================================
            # 1. Determine the timeout based on the user's role
            # ====================================================
            # Try to get the role from the active membership in the session
            user_role = request.user.role  # Fallback
            
            # 1a. Try middleware-populated membership
            m = getattr(request, 'membership', None)
            if m:
                user_role = m.role
            # 1b. If no middleware membership, check the session ID
            elif request.session.get('active_membership_id'):
                from apps.accounts.models import Membership
                _m = Membership.objects.filter(id=request.session['active_membership_id']).first()
                if _m:
                    user_role = _m.role

            # ====================================================
            # 2. Apply the timeout
            # ====================================================
            if user_role in ['company_cashier', 'stock_controller', 'company_staff', 'company_agent']:
                timeout = self.pos_timeout
            else:
                timeout = self.default_timeout

            # ====================================================
            # 3. Check inactivity
            # ====================================================
            last_activity = request.session.get('_last_activity')

            if last_activity and (now - last_activity) > timeout:
                logout(request)
                request.session.flush()
                login_url = reverse('account_login')
                return redirect(f'{login_url}?next={request.path}')

            # 4. Update last activity
            request.session['_last_activity'] = now
            request.session.modified = True

        return self.get_response(request)

class LastActivityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            now = timezone.now()
            last = getattr(request.user, 'last_activity', None)
            # Throttle DB writes to at most once per minute
            if last is None or (now - last) > timedelta(seconds=60):
                request.user.last_activity = now
                request.user.save(update_fields=['last_activity'])
        return self.get_response(request)