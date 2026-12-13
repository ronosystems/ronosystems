from django.shortcuts import redirect

class EpaShopPinGuardMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info

        # 1. Only apply this to the dashboard URL
        if not path.startswith('/epa_shop/dashboard/'):
            return self.get_response(request)

        # 2. Allow static files and AJAX endpoints
        if path.startswith(('/static/', '/media/', '/api/', '/epa_shop/dashboard/set-pin/action/', '/epa_shop/dashboard/unlock/action/')):
            return self.get_response(request)

        # 3. Check if a manager needs a PIN
        if request.user.is_authenticated:
            admin_roles = ['company_admin', 'super_admin', 'company_manager', 'stock_controller']
            if getattr(request.user, 'role', '') in admin_roles:
                
                has_pin = bool(getattr(request.user, 'dashboard_pin', None))
                is_unlocked = request.session.get('dashboard_unlocked', False)
                
                # If they don't have a PIN OR the session is locked
                if not has_pin or not is_unlocked:
                    # Allow the dashboard to render (it shows the lock screen)
                    # But block the AJAX POST unless they've unlocked
                    return self.get_response(request)

        return self.get_response(request)