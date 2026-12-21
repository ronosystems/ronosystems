# apps/companies/homepage_views.py

"""
Tenant-generic homepage management.

Applies to every business type. Products are looked up per vertical
(Electronics for EPA, livestock for Kuku Biz, etc.) via each vertical's
integration dict, so this view doesn't hardcode any single app.

The featured-product model currently lives in apps.epa_shop.models.
Long-term it should move to apps.companies.models, but views are
independent of that — they just import it.
"""

from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.http import JsonResponse
from django.db.models import Q

from apps.companies.support_utils import get_active_company
from apps.companies.business_types import BusinessTypeEnum

# Featured-product model — still in epa_shop for now.
from apps.epa_shop.models import HomepageFeaturedProduct, ProductImage


# ============================================
# PRODUCT MODEL RESOLUTION PER VERTICAL
# ============================================

def _get_product_models(company):
    """
    Return a dict of {slug: model_class} for this company's vertical,
    e.g. {'smartphone': Smartphone, 'featurephone': FeaturePhone,
          'electronic': Electronic, 'accessory': Accessory}
    for EPA, or whatever Kuku Biz / Supermarket define.

    Returns an empty dict if the vertical doesn't declare product models.
    """
    bt = None
    slug = getattr(company, 'business_type_slug', None)
    if slug:
        bt = BusinessTypeEnum.get_by_slug(slug)
    elif getattr(company, 'business_type', None):
        bt = BusinessTypeEnum.get_by_name(company.business_type.name)

    if not bt:
        return {}

    integration = bt.value.get('integration') or {}
    module = integration.get('module')
    if not module:
        return {}

    # Vertical-specific product models. Extend as you add verticals.
    if module == 'epa_shop':
        from apps.epa_shop.models import Smartphone, FeaturePhone, Electronic, Accessory
        return {
            'smartphone': Smartphone,
            'featurephone': FeaturePhone,
            'electronic': Electronic,
            'accessory': Accessory,
        }
    # if module == 'supermarket':
    #     from apps.supermarket.models import Product
    #     return {'product': Product}

    # if module == 'kuku_biz':
    #     from apps.kuku_biz.models import InventoryItem, EggSaleItem
    #     return {'inventory_item': InventoryItem, 'egg_sale_item': EggSaleItem}

    return {}


# ============================================
# SEARCH API
# ============================================

@login_required
def search_products_api(request):
    """AJAX endpoint for product search in the homepage manager."""
    company, _is_viewing = get_active_company(request)
    if not company:
        return JsonResponse({'results': []})

    query = request.GET.get('q', '').strip()
    ptype = request.GET.get('type', '').strip()

    if len(query) < 1 or not ptype:
        return JsonResponse({'results': []})

    models = _get_product_models(company)
    model = models.get(ptype)
    if not model:
        return JsonResponse({'results': []})

    qs = model.objects.filter(company=company, is_active=True)
    qs = qs.filter(
        Q(name__icontains=query) |
        Q(brand__icontains=query) |
        Q(product_code__icontains=query) |
        Q(barcode__icontains=query)
    ).order_by('name')[:10]

    results = []
    for p in qs:
        results.append({
            'id': p.id,
            'name': p.name,
            'brand': getattr(p, 'brand', '') or '',
            'product_code': getattr(p, 'product_code', '') or '',
            'price': str(getattr(p, 'selling_price', 0)),
            'type': ptype,
        })

    return JsonResponse({'results': results})


# ============================================
# MANAGE HOMEPAGE
# ============================================

@login_required
def manage_homepage(request):
    """Manage the public homepage for the active tenant (any business type)."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.error(request, "You must be on a company domain to manage the homepage.")
        return redirect('dashboard-router')

    role = getattr(request.user, 'role', None)
    if not is_viewing_company and role not in (
        'super_admin', 'company_admin', 'stock_controller', 'customer_care',
    ):
        messages.error(request, "You do not have permission to manage the homepage.")
        return redirect('dashboard-router')

    product_models = _get_product_models(company)

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'add_product':
            section = request.POST.get('section')
            product_type = request.POST.get('product_type')
            product_id = request.POST.get('product_id')
            custom_price = request.POST.get('custom_price')
            display_order = request.POST.get('display_order', 0)

            model_class = product_models.get(product_type)
            if model_class:
                content_type = ContentType.objects.get_for_model(model_class)

                exists = HomepageFeaturedProduct.objects.filter(
                    company=company, section=section,
                    content_type=content_type, object_id=product_id,
                ).exists()

                if exists:
                    messages.warning(request, "This product is already in that section.")
                else:
                    HomepageFeaturedProduct.objects.create(
                        company=company,
                        section=section,
                        content_type=content_type,
                        object_id=product_id,
                        custom_price=custom_price if custom_price else None,
                        display_order=display_order,
                    )
                    messages.success(request, "Product added to homepage successfully!")

        elif action == 'delete_product':
            item_id = request.POST.get('item_id')
            HomepageFeaturedProduct.objects.filter(id=item_id, company=company).delete()
            messages.success(request, "Product removed from homepage.")

        return redirect('companies:manage-homepage')

    # ============================================
    # GET request
    # ============================================
    # Build a per-type queryset dict so the template can iterate without
    # hardcoding EPA models.
    product_qs = {}
    for key, model in product_models.items():
        product_qs[key] = model.objects.filter(company=company, is_active=True)

    current_items = list(
        HomepageFeaturedProduct.objects
        .filter(company=company)
        .select_related('content_type')
    )

    # Attach the preview image
    for item in current_items:
        img_url = None

        gallery_img = ProductImage.objects.filter(
            company=company,
            content_type=item.content_type,
            object_id=item.object_id,
            is_active=True,
        ).order_by('-is_primary', 'display_order', 'id').first()

        if gallery_img:
            gal_url = gallery_img.image_url
            if gal_url and gal_url != "None":
                img_url = gal_url

        if not img_url:
            product = item.product
            if product and getattr(product, 'image', None):
                prod_url = product.image_url
                if prod_url and prod_url != "None":
                    img_url = prod_url

        if img_url == "None":
            img_url = None

        item.dynamic_preview_image = img_url

    sections = {
        'new_arrival':    [i for i in current_items if i.section == 'new_arrival'],
        'discounted':     [i for i in current_items if i.section == 'discounted'],
        'flash_sale':     [i for i in current_items if i.section == 'flash_sale'],
        'amazing_deals':  [i for i in current_items if i.section == 'amazing_deals'],
    }

    banner_items = [item for item in current_items if item.dynamic_preview_image]

    context = {
        # Rename to a generic key so the template isn't EPA-specific
        'product_querysets': product_qs,
        # Backwards-compat for the existing EPA template
        'phones':       product_qs.get('phone'),
        'electronics':  product_qs.get('electronic'),
        'accessories':  product_qs.get('accessory'),
        'sections':     sections,
        'banner_items': banner_items,
        'company':      company,
        'is_viewing_company': is_viewing_company,
    }

    return render(request, 'companies/manage_homepage.html', context)