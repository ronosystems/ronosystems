from django.shortcuts import redirect
from django.http import JsonResponse


class EpaShopPinGuardMiddleware:
    """
    Guards /epa_shop/dashboard/ so admin roles must have a dashboard PIN
    and an unlocked session to read dashboard data.

    - Static/media/API/PIN endpoints/POS are exempt.
    - HTML page requests are allowed through while locked so the
      Dashboard Lock Screen overlay can render.
    - JSON/AJAX requests are blocked with 401/403 until unlocked.
    - Does NOT bounce users back to POS lock screen; the Dashboard
      Lock Screen handles the PIN prompt.
    """

    DASHBOARD_PREFIXES = (
        '/epa_shop/dashboard/',
    )

    EXEMPT_PREFIXES = (
        '/static/',
        '/media/',
        '/api/',
        '/epa_shop/dashboard/set-pin/action/',
        '/epa_shop/dashboard/unlock/action/',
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

    def _is_dashboard(self, path: str) -> bool:
        return any(path.startswith(p) for p in self.DASHBOARD_PREFIXES)

    def _is_exempt(self, path: str) -> bool:
        return any(path.startswith(p) for p in self.EXEMPT_PREFIXES)

    def _wants_json(self, request) -> bool:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return True
        accept = request.headers.get('accept', '') or ''
        return 'application/json' in accept

    def __call__(self, request):
        path = request.path_info or ''

        # Only guard EPA dashboard
        if not self._is_dashboard(path):
            return self.get_response(request)

        # Always allow static/media/API/PIN endpoints/POS
        if self._is_exempt(path):
            return self.get_response(request)

        # Unauthenticated: let Django's login flow handle it
        if not request.user.is_authenticated:
            return self.get_response(request)

        # Resolve effective role (membership overrides stale user.role)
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

        # If user is in POS mode (pos_company_id) and has NOT unlocked POS cashier,
        # do NOT send them back to POS lock screen. Let the Dashboard Lock Screen
        # handle it instead.
        # (The dashboard view itself will check dashboard PIN and show the lock screen.)

        if role in self.ADMIN_ROLES:
            has_pin = bool(getattr(request.user, 'dashboard_pin', None))
            unlocked = bool(request.session.get('dashboard_unlocked', False))

            if not has_pin or not unlocked:
                # Block data/AJAX calls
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
                # Allow HTML page so the Dashboard Lock Screen shows
                return self.get_response(request)

        return self.get_response(request)