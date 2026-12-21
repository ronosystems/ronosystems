from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q
from .models import Category, Electronic, FeaturePhone, Smartphone, Accessory, Unit
from apps.companies.support_utils import get_active_company


# ============================================
# HELPER FUNCTIONS
# ============================================

def is_admin_or_manager(user):
    """Check if user is super admin, company admin, or stock controller."""
    return getattr(user, 'role', None) in ['super_admin', 'company_admin', 'stock_controller']


# ============================================
# CATEGORY VIEWS
# ============================================

@login_required
def category_list(request):
    """List all categories with product counts per type."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    categories = Category.objects.filter(company=company)

    # Count actual PRODUCTS under categories of each type
    # (Include legacy 'phones' category type in smartphone/phone count if any remain)
    smartphone_cats = categories.filter(category_type__in=['smartphone', 'phones'])
    featurephone_cats = categories.filter(category_type='featurephone')
    electronics_cats = categories.filter(category_type='electronics')
    accessories_cats = categories.filter(category_type='accessories')

    smartphones_count = Smartphone.objects.filter(
        company=company, category__in=smartphone_cats, is_active=True
    ).count()
    featurephones_count = FeaturePhone.objects.filter(
        company=company, category__in=featurephone_cats, is_active=True
    ).count()
    electronics_count = Electronic.objects.filter(
        company=company, category__in=electronics_cats, is_active=True
    ).count()
    accessories_count = Accessory.objects.filter(
        company=company, category__in=accessories_cats, is_active=True
    ).count()

    active_count = categories.filter(is_active=True).count()

    context = {
        'categories': categories,
        'electronics_count': electronics_count,
        'phones_count': smartphones_count,          # template shows "SMARTPHONES"
        'featurephones_count': featurephones_count, # template shows "FEATURE PHONES"
        'accessories_count': accessories_count,     # template shows "ACCESSORIES"
        'active_count': active_count,
        'page_title': 'Categories',
        'page_subtitle': 'Product categories',
    }
    return render(request, 'epa_shop/categories.html', context)


@login_required
def category_create(request):
    """Create a new category"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to create categories.')
        return redirect('epa-categories')

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        category_type = request.POST.get('category_type', '').strip()
        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') == 'on'

        if not name:
            messages.error(request, 'Category name is required.')
            return render(request, 'epa_shop/category_form.html', {
                'page_title': 'Add Category',
                'page_subtitle': 'Create a new category',
            })

        if not category_type:
            messages.error(request, 'Category type is required.')
            return render(request, 'epa_shop/category_form.html', {
                'page_title': 'Add Category',
                'page_subtitle': 'Create a new category',
            })

        if Category.objects.filter(company=company, name=name).exists():
            messages.error(request, f'Category "{name}" already exists.')
            return render(request, 'epa_shop/category_form.html', {
                'page_title': 'Add Category',
                'page_subtitle': 'Create a new category',
            })

        try:
            Category.objects.create(
                company=company,
                name=name,
                category_type=category_type,
                description=description,
                is_active=is_active
            )
            messages.success(request, f'Category "{name}" created successfully!')
            return redirect('epa-categories')
        except Exception as e:
            messages.error(request, f'Error creating category: {str(e)}')

    return render(request, 'epa_shop/category_form.html', {
        'page_title': 'Add Category',
        'page_subtitle': 'Create a new category',
    })


@login_required
def category_edit(request, pk):
    """Edit a category"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to edit categories.')
        return redirect('epa-categories')

    category = get_object_or_404(Category, pk=pk, company=company)

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        category_type = request.POST.get('category_type', '').strip()
        description = request.POST.get('description', '').strip()
        is_active = request.POST.get('is_active') == 'on'

        if not name:
            messages.error(request, 'Category name is required.')
            return render(request, 'epa_shop/category_form.html', {
                'category': category,
                'page_title': 'Edit Category',
                'page_subtitle': 'Update category details',
            })

        if not category_type:
            messages.error(request, 'Category type is required.')
            return render(request, 'epa_shop/category_form.html', {
                'category': category,
                'page_title': 'Edit Category',
                'page_subtitle': 'Update category details',
            })

        if Category.objects.filter(company=company, name=name).exclude(pk=pk).exists():
            messages.error(request, f'Category "{name}" already exists.')
            return render(request, 'epa_shop/category_form.html', {
                'category': category,
                'page_title': 'Edit Category',
                'page_subtitle': 'Update category details',
            })

        try:
            category.name = name
            category.category_type = category_type
            category.description = description
            category.is_active = is_active
            category.save()
            messages.success(request, f'Category "{name}" updated successfully!')
            return redirect('epa-categories')
        except Exception as e:
            messages.error(request, f'Error updating category: {str(e)}')

    return render(request, 'epa_shop/category_form.html', {
        'category': category,
        'page_title': 'Edit Category',
        'page_subtitle': 'Update category details',
    })


@login_required
def category_delete(request, pk):
    """Delete a category"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to delete categories.')
        return redirect('epa-categories')

    category = get_object_or_404(Category, pk=pk, company=company)

    if request.method == 'POST':
        try:
            category_name = category.name
            category.delete()
            messages.success(request, f'Category "{category_name}" deleted successfully!')
            return redirect('epa-categories')
        except Exception as e:
            messages.error(request, f'Error deleting category: {str(e)}')

    context = {
        'category': category,
        'page_title': 'Delete Category',
        'page_subtitle': 'Confirm deletion',
    }
    return render(request, 'epa_shop/category_delete.html', context)


@login_required
def category_products(request, pk):
    """View products in a category"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    category = get_object_or_404(Category, pk=pk, company=company)
    products = []

    if category.category_type in ('phones', 'smartphone', 'featurephone'):
        smartphones = Smartphone.objects.filter(
            company=company, category=category, is_active=True
        )
        for item in smartphones:
            stock = Unit.objects.filter(smartphone=item, status='available').count()
            products.append({
                'id': item.id,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model,
                'stock': stock,
                'price': item.selling_price,
                'type': 'Smartphone',
                'product_code': item.product_code if item.product_code else f"P{item.id}",
                'has_units': True,
                'has_code': bool(item.product_code),
            })

        featurephones = FeaturePhone.objects.filter(
            company=company, category=category, is_active=True
        )
        for item in featurephones:
            stock = Unit.objects.filter(featurephone=item, status='available').count()
            products.append({
                'id': item.id,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model,
                'stock': stock,
                'price': item.selling_price,
                'type': 'Feature Phone',
                'product_code': item.product_code if item.product_code else f"P{item.id}",
                'has_units': True,
                'has_code': bool(item.product_code),
            })

    elif category.category_type == 'electronics':
        items = Electronic.objects.filter(company=company, category=category, is_active=True)
        for item in items:
            stock = Unit.objects.filter(electronic=item, status='available').count()
            products.append({
                'id': item.id,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model_number,
                'stock': stock,
                'price': item.selling_price,
                'type': 'Electronic',
                'product_code': item.product_code if item.product_code else f"E{item.id}",
                'has_units': True,
                'has_code': bool(item.product_code),
            })

    elif category.category_type == 'accessories':
        items = Accessory.objects.filter(company=company, category=category, is_active=True)
        for item in items:
            total_stock = 0
            for stock_obj in item.branch_stocks.all():
                total_stock += stock_obj.quantity_in_stock

            products.append({
                'id': item.id,
                'name': item.display_name,
                'brand': item.brand,
                'model': item.model,
                'stock': total_stock,
                'price': item.selling_price,
                'type': 'Accessory',
                'product_code': item.product_code if item.product_code else f"A{item.id}",
                'has_units': False,
                'has_code': bool(item.product_code),
            })

    products.sort(key=lambda x: x['name'])

    context = {
        'category': category,
        'products': products,
        'total_count': len(products),
        'page_title': f'Products in {category.name}',
        'page_subtitle': 'Category products',
    }
    return render(request, 'epa_shop/category_products.html', context)


@login_required
def category_toggle_status(request, pk):
    """Toggle category active status"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to change category status.')
        return redirect('epa-categories')

    category = get_object_or_404(Category, pk=pk, company=company)

    if request.method == 'POST':
        category.is_active = not category.is_active
        category.save()
        status = 'activated' if category.is_active else 'deactivated'
        messages.success(request, f'Category "{category.name}" has been {status}.')
        return redirect('epa-categories')

    return redirect('epa-categories')