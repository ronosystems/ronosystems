# apps/epa_shop/middleware.py
from django.http import JsonResponse


class EpaShopPinGuardMiddleware:
    """
    Guards the EPA dashboard with a 4-digit PIN.

    - Locks the dashboard session when navigating to /epa_shop/dashboard/
      (or /dashboard/ if it routes to EPA).
    - Skips the entry-lock once after a successful unlock (just_unlocked).
    - Blocks JSON/AJAX calls to the EPA dashboard while locked.
    - Lets HTML through so dashboard_locked.html can render.
    - Exempts PIN endpoints, static/media/API, and POS.
    """

    DASHBOARD_PREFIXES = ('/epa_shop/dashboard/',)
    ENTRY_LOCK_PATHS = ('/dashboard/', '/epa_shop/dashboard/')

    EXEMPT_PREFIXES = (
        '/static/',
        '/media/',
        '/api/',
        '/epa_shop/dashboard/set-pin/action/',
        '/epa_shop/dashboard/unlock/action/',
        '/epa_shop/dashboard/lock/action/',
        '/epa_shop/pos/',
    )

    ADMIN_ROLES = {
        'company_admin',
        'super_admin',
        'company_manager',
        'stock_controller',
        'company_owner',
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_dashboard(self, path):
        return any(path.startswith(p) for p in self.DASHBOARD_PREFIXES)

    def _is_exempt(self, path):
        return any(path.startswith(p) for p in self.EXEMPT_PREFIXES)

    def _is_entry_path(self, path):
        return any(path.startswith(p) for p in self.ENTRY_LOCK_PATHS)

    def _wants_json(self, request):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return True
        accept = request.headers.get('accept', '') or ''
        return 'application/json' in accept

    def _effective_role(self, request):
        role = getattr(request.user, 'role', '') or ''
        try:
            from apps.companies.context_processors import _get_effective_company
            ec = _get_effective_company(request)
            if ec:
                m = request.user.memberships.filter(
                    company_id=ec.id, is_active=True
                ).only('role').first()
                if m and m.role:
                    role = m.role
        except Exception:
            pass
        return role

    def __call__(self, request):
        path = request.path_info or ''

        # 1. Exempt paths (PIN endpoints, static, media, API, POS)
        if self._is_exempt(path):
            return self.get_response(request)

        # 2. Unauthenticated — let login flow handle it
        if not request.user.is_authenticated:
            return self.get_response(request)

        role = self._effective_role(request)

        # 3. Entry-lock on /dashboard/ or /epa_shop/dashboard/
        if role in self.ADMIN_ROLES and self._is_entry_path(path):
            if request.session.pop('just_unlocked', False):
                # First load right after unlock — skip entry-lock
                request.session.modified = True
            else:
                request.session['dashboard_unlocked'] = False
                request.session.modified = True

        # 4. Block JSON/AJAX to EPA dashboard while locked
        if self._is_dashboard(path) and role in self.ADMIN_ROLES:
            has_pin = bool(getattr(request.user, 'dashboard_pin', None))
            unlocked = bool(request.session.get('dashboard_unlocked', False))

            if not has_pin or not unlocked:
                if self._wants_json(request):
                    return JsonResponse(
                        {
                            'error': 'Dashboard PIN required.'
                                     if not has_pin else 'Dashboard locked.',
                            'pin_required': not has_pin,
                            'locked': True,
                        },
                        status=403 if not has_pin else 401,
                    )
                # HTML falls through to the view gate
                return self.get_response(request)

        return self.get_response(request)