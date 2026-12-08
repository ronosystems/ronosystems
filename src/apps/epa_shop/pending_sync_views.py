# apps/epa_shop/pending_sync_views.py
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from apps.companies.support_utils import get_active_company


@login_required
def pending_sync_page(request):
    """
    Renders the page that displays pending offline records (Sales & Orders)
    stored in the browser's IndexedDB.
    """
    company, is_viewing_company = get_active_company(request)
    if not company:
        return redirect('/dashboard/')
        
    context = {
        'company': company,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Pending Offline Sync',
        'page_subtitle': 'Records saved on this device waiting to sync',
    }
    return render(request, 'epa_shop/pending_sync.html', context)