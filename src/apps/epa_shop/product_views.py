import csv
import json
import time
import uuid  
import openpyxl
import cloudinary
import cloudinary.uploader


from io import TextIOWrapper
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Q, F
from decimal import Decimal
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.http import JsonResponse, HttpResponse, Http404
from django.utils import timezone
from apps.companies.models import Branch
from .models import Electronic, Smartphone, FeaturePhone, Accessory, DiscontinuedProduct, Category, Unit, Sale, SaleItem, Owner, ProductImage, BranchStock
from django.contrib.auth import get_user_model
from .utils import record_stock_movement
from django.db import transaction
from django.views.decorators.http import require_POST
from django.contrib.contenttypes.models import ContentType
from openpyxl.utils import get_column_letter
from openpyxl.styles import Font, PatternFill
from decimal import Decimal, InvalidOperation
from apps.companies.support_utils import get_active_company


User = get_user_model()



def _cloudinary_configure():
    """Match accounts.profile_picture_upload's config pattern."""
    cfg = getattr(settings, 'CLOUDINARY_STORAGE', {})
    cloudinary.config(
        cloud_name=cfg.get('CLOUD_NAME', ''),
        api_key=cfg.get('API_KEY', ''),
        api_secret=cfg.get('API_SECRET', ''),
        secure=True,
    )


def _upload_product_image_to_cloudinary(uploaded_file, folder='epa_shop/products'):
    """
    Upload to Cloudinary and return the public_id, mirroring the
    accounts.profile_picture_upload pattern. Returns None on failure.
    """
    if not uploaded_file:
        return None

    try:
        _cloudinary_configure()

        # Unique public_id per upload, same idea as profiles
        base = f"{folder}/p_{int(time.time() * 1000)}"

        result = cloudinary.uploader.upload(
            uploaded_file,
            public_id=base,
            overwrite=False,
            resource_type='image',
        )
        public_id = result.get('public_id') or base
        print(f"✅ Cloudinary upload OK: {public_id}")
        return public_id
    except Exception as e:
        import traceback
        print(f"❌ Cloudinary upload FAILED: {e}")
        traceback.print_exc()
        return None



# ============================================
# BARCODE / LABEL IMPORT
# ============================================

from django.http import FileResponse, Http404
from .barcode_utils import (
    build_label_pdf,
    build_label_sheet_pdf,
    generate_barcode_image,
)


PRODUCT_MODELS = {
    'smartphone':   Smartphone,
    'featurephone': FeaturePhone,
    'electronic':   Electronic,
    'accessory':    Accessory,
}



# ============================================
# HELPER FUNCTION - Get product by code
# ============================================

def get_product_by_code(company, product_code):
    """Get a product by its product code across all models"""
    try:
        product = Smartphone.objects.get(company=company, product_code=product_code)
        return product, 'Smartphone'
    except Smartphone.DoesNotExist:
        pass

    try:
        product = FeaturePhone.objects.get(company=company, product_code=product_code)
        return product, 'FeaturePhone'
    except FeaturePhone.DoesNotExist:
        pass
    
    try:
        product = Electronic.objects.get(company=company, product_code=product_code)
        return product, 'Electronic'
    except Electronic.DoesNotExist:
        pass
    
    try:
        product = Accessory.objects.get(company=company, product_code=product_code)
        return product, 'Accessory'
    except Accessory.DoesNotExist:
        pass
    
    return None, None


# ============================================
# HELPER FUNCTIONS - User Role Checks
# ============================================

def is_admin_or_manager(user):
    """Check if user is super admin, company admin, or stock controller"""
    return user.role in ['super_admin', 'company_admin', 'company_manager', 'stock_controller', 'company_cashier']


def is_cashier(user):
    """Check if user is a cashier"""
    return user.role == 'company_cashier'


def is_agent(user):
    """Check if user is an agent"""
    return user.role == 'company_agent'


def is_staff(user):
    """Check if user is staff"""
    return user.role == 'company_staff'


def is_stock_controller(user):
    """Check if user is a stock controller"""
    return user.role == 'stock_controller'


def can_manage_product_images(user):
    if not user or not user.is_authenticated:
        return False
    if getattr(user, 'is_superuser', False):
        return True
    return getattr(user, 'role', None) in ['super_admin', 'company_admin', 'stock_controller']


def get_user_branch(user):
    """Get the user's branch"""
    return user.branch if user else None


def get_user_owned_units(user):
    """Get units owned by the user (for agents)"""
    if not user:
        return []
    owner = Owner.objects.filter(company=user.company, phone=user.phone).first()
    if owner:
        return Unit.objects.filter(owner=owner).values_list('id', flat=True)
    return []


def filter_by_user_access(queryset, user, model_type='product'):
    """Filter queryset based on user's role"""
    if not user:
        return queryset
    
    if is_admin_or_manager(user):
        return queryset
    
    user_branch = get_user_branch(user)
    
    if is_cashier(user):
        if user_branch:
            return queryset
        return queryset
    
    if is_agent(user):
        owner = Owner.objects.filter(company=user.company, phone=user.phone).first()
        if owner:
            return queryset.filter(owner=owner)
        return queryset.none()
    
    if is_staff(user):
        if user_branch:
            return queryset
        return queryset
    
    return queryset


def filter_units_by_user_access(units_queryset, user):
    """Filter units based on user's role"""
    if not user:
        return units_queryset
    
    if is_admin_or_manager(user):
        return units_queryset
    
    user_branch = get_user_branch(user)
    
    if is_cashier(user) or is_staff(user):
        if user_branch:
            # 👇 CHANGED: Filter by the Unit's branch, not the Phone's branch
            return units_queryset.filter(branch=user_branch)
        return units_queryset
    
    if is_agent(user):
        owner = Owner.objects.filter(company=user.company, phone=user.phone).first()
        if owner:
            return units_queryset.filter(owner=owner, status='available')
        return units_queryset.none()
    
    return units_queryset


def filter_sales_by_user_access(sales_queryset, user):
    """Filter sales based on user's role"""
    if not user:
        return sales_queryset
    
    if is_admin_or_manager(user):
        return sales_queryset
    
    user_branch = get_user_branch(user)
    
    if is_cashier(user):
        if user_branch:
            return sales_queryset.filter(branch=user_branch)
        return sales_queryset
    
    if is_agent(user):
        return sales_queryset.filter(sold_by=user)
    
    if is_staff(user):
        if user_branch:
            return sales_queryset.filter(branch=user_branch)
        return sales_queryset
    
    return sales_queryset


def get_or_create_owner_from_user(user, company=None):
    """
    Get or create an Owner record from a User.
    
    Args:
        user: The user to create the owner from
        company: The company to assign the owner to (required for super admin in support mode)
    
    Returns:
        Owner instance or None
    """
    if not user:
        return None
    
    # Determine which company to use (support mode aware)
    effective_company = company or user.company
    
    if not effective_company:
        print(f"⚠️ Warning: Cannot create Owner - no company for user {user.username}")
        return None
    
    # Use phone OR username as the identifier
    identifier = user.phone or user.username
    
    # Check if user already has an owner record for this company
    owner = Owner.objects.filter(
        company=effective_company,
        phone=identifier
    ).first()
    
    if owner:
        return owner
    
    # Create owner from user data
    try:
        owner = Owner.objects.create(
            company=effective_company,
            name=user.get_full_name() or user.username,
            phone=user.phone or '',
            email=user.email or '',
            is_active=True
        )
        print(f"✅ Created Owner '{owner.name}' for company '{effective_company.name}'")
        return owner
    except Exception as e:
        print(f"❌ Failed to create Owner: {e}")
        return None


# ============================================
# ALL UNITS VIEW - Smartphones + FeaturePhones + Electronics
# ============================================

@login_required
def all_units_combined(request):
    """View all units (smartphones, featurephones, and electronics) in one page."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # 1. Fetch BOTH phones (Smartphone/FeaturePhone) and electronics
    units = Unit.objects.filter(
        Q(smartphone__company=company)
        | Q(featurephone__company=company)
        | Q(electronic__company=company)
    ).select_related('smartphone', 'featurephone', 'electronic', 'branch').order_by('-created_at')

    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)

    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        # Attach model name for the table
        if unit.smartphone_id:
            unit.model_display = unit.smartphone.model or '-'
        elif unit.featurephone_id:
            unit.model_display = unit.featurephone.model or '-'
        elif unit.electronic_id:
            unit.model_display = unit.electronic.model_number or '-'
        else:
            unit.model_display = '-'

        # Attach sale if it exists (for the Sold tab)
        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None

    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    context = {
        'units': units,
        'branches': branches,
        'unit_type': 'Combined',
        'unit_label': 'Identifier',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'All Units',
        'page_subtitle': 'All IMEIs and Serial numbers combined',
    }
    return render(request, 'epa_shop/all_units.html', context)


# ============================================
# ALL SMARTPHONE UNITS
# ============================================

@login_required
def all_smartphone_units(request):
    """View all smartphone units (IMEI numbers) across Smartphones."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    units = Unit.objects.filter(
        smartphone__company=company,
        smartphone__is_active=True,
    ).select_related('smartphone', 'branch').order_by('-created_at')

    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)

    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None

    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    context = {
        'units': units,
        'branches': branches,
        'unit_type': 'Smartphone',
        'unit_label': 'IMEI',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'Smartphone Units (IMEI)',
        'page_subtitle': 'All IMEI numbers across all smartphone products',
    }
    return render(request, 'epa_shop/all_units.html', context)


# ============================================
# ALL FEATURE PHONE UNITS
# ============================================

@login_required
def all_featurephone_units(request):
    """View all feature phone units (IMEI numbers) across FeaturePhones."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    units = Unit.objects.filter(
        featurephone__company=company,
        featurephone__is_active=True,
    ).select_related('featurephone', 'branch').order_by('-created_at')

    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)

    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None

    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    context = {
        'units': units,
        'branches': branches,
        'unit_type': 'FeaturePhone',
        'unit_label': 'IMEI',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'Feature Phone Units (IMEI)',
        'page_subtitle': 'All IMEI numbers across all feature phone products',
    }
    return render(request, 'epa_shop/all_units.html', context)


# ============================================
# ALL ELECTRONIC UNITS
# ============================================

@login_required
def all_electronic_units(request):
    """View all electronic units (Serial numbers) across all products."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    units = Unit.objects.filter(
        electronic__company=company,
        electronic__is_active=True
    ).select_related('electronic', 'branch').order_by('-created_at')

    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)

    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None

    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    context = {
        'units': units,
        'branches': branches,
        'unit_type': 'Electronic',
        'unit_label': 'Serial',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'Electronic Units (Serial)',
        'page_subtitle': 'All serial numbers across all electronic products',
    }
    return render(request, 'epa_shop/all_units.html', context)

# ============================================
# UNIT EDIT - Inline Edit
# ============================================

@login_required
def unit_edit(request, unit_id):
    """Edit a unit's details (IMEI/Serial number)"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    unit = get_object_or_404(Unit, id=unit_id)
    
    # Check if unit belongs to company
    product = None
    product_type = None
    if unit.smartphone_id:
        product = unit.smartphone
        product_type = 'Smartphone'
    elif unit.featurephone_id:
        product = unit.featurephone
        product_type = 'FeaturePhone'
    elif unit.electronic_id:
        product = unit.electronic
        product_type = 'Electronic'
    
    if not product or product.company != company:
        messages.error(request, 'You do not have permission to edit this unit.')
        return redirect('/epa_shop/products/')
    
    # Check permissions (skip in support mode)
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if not owner or unit.owner != owner:
                messages.error(request, 'You do not have permission to edit this unit.')
                return redirect('/epa_shop/products/')
        elif not is_admin_or_manager(request.user) and not is_cashier(request.user):
            user_branch = get_user_branch(request.user)
            product_branch = product.branch if product else None
            if user_branch and product_branch and product_branch.id != user_branch.id:
                messages.error(request, 'You do not have permission to edit units from other branches.')
                return redirect('/epa_shop/products/')
    
    # Get company employees
    employees = User.objects.filter(company=company, is_active=True)
    if not is_admin_or_manager(request.user) and not is_viewing_company:
        user_branch = get_user_branch(request.user)
        if user_branch:
            employees = employees.filter(branch=user_branch)
    employees = employees.order_by('first_name', 'last_name')
    
    next_url = request.GET.get('next', f'/epa_shop/products/{product.product_code}/units/')
    
    if request.method == 'POST':
        try:
            identifier = request.POST.get('identifier', '').strip()
            status = request.POST.get('status', 'available')
            owner_id = request.POST.get('owner_id')
            
            if not identifier:
                messages.error(request, 'Identifier is required.')
                return render(request, 'epa_shop/unit_edit.html', {
                    'unit': unit,
                    'product': product,
                    'product_type': product_type,
                    'employees': employees,
                    'next_url': next_url,
                    'page_title': 'Edit Unit',
                    'page_subtitle': 'Update unit details',
                })
            
            if Unit.objects.filter(identifier=identifier).exclude(id=unit_id).exists():
                messages.error(request, f'Identifier "{identifier}" already exists.')
                return render(request, 'epa_shop/unit_edit.html', {
                    'unit': unit,
                    'product': product,
                    'product_type': product_type,
                    'employees': employees,
                    'next_url': next_url,
                    'page_title': 'Edit Unit',
                    'page_subtitle': 'Update unit details',
                })
            
            unit.identifier = identifier
            unit.status = status
            
            if owner_id:
                try:
                    user = User.objects.get(id=owner_id, company=company)
                    owner = get_or_create_owner_from_user(user, company=company)
                    unit.owner = owner
                    unit.owner_name = owner.name
                    unit.owner_phone = owner.phone
                except User.DoesNotExist:
                    unit.owner = None
                    unit.owner_name = ''
                    unit.owner_phone = ''
            else:
                unit.owner = None
                unit.owner_name = ''
                unit.owner_phone = ''
            
            unit.save()
            
            if status == 'available':
                if unit.smartphone_id:
                    available_count = Unit.objects.filter(smartphone=product, status='available').count()
                    product.total_quantity_in_stock = available_count
                    product.save()
                elif unit.featurephone_id:
                    available_count = Unit.objects.filter(featurephone=product, status='available').count()
                    product.total_quantity_in_stock = available_count
                    product.save()
                elif unit.electronic_id:
                    available_count = Unit.objects.filter(electronic=product, status='available').count()
                    product.total_quantity_in_stock = available_count
                    product.save()
            
            messages.success(request, 'Unit updated successfully!')
            return redirect(next_url)
            
        except Exception as e:
            messages.error(request, f'Error updating unit: {str(e)}')
    
    context = {
        'unit': unit,
        'product': product,
        'product_type': product_type,
        'employees': employees,
        'next_url': next_url,
        'page_title': 'Edit Unit',
        'page_subtitle': 'Update unit details',
    }
    return render(request, 'epa_shop/unit_edit.html', context)


# ============================================
# UNIT TRANSFER - Change Ownership
# ============================================

@login_required
def unit_transfer(request, unit_id):
    """Transfer unit ownership to an employee"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    unit = get_object_or_404(Unit, id=unit_id)
    
    product = None
    product_type = None
    if unit.smartphone_id:
        product = unit.smartphone
        product_type = 'Smartphone'
    elif unit.featurephone_id:
        product = unit.featurephone
        product_type = 'FeaturePhone'
    elif unit.electronic_id:
        product = unit.electronic
        product_type = 'Electronic'
    
    if not product or product.company != company:
        messages.error(request, 'You do not have permission to transfer this unit.')
        return redirect('/epa_shop/products/')
    
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if not owner or unit.owner != owner:
                messages.error(request, 'You do not have permission to transfer this unit.')
                return redirect('/epa_shop/products/')
        elif not is_admin_or_manager(request.user):
            user_branch = get_user_branch(request.user)
            product_branch = product.branch if product else None
            if user_branch and product_branch and product_branch.id != user_branch.id:
                messages.error(request, 'You do not have permission to transfer units from other branches.')
                return redirect('/epa_shop/products/')
    
    if unit.status not in ['available', 'reserved']:
        messages.error(request, 'Only available or reserved units can be transferred.')
        return redirect(f'/epa_shop/products/{product.product_code}/units/')
    
    employees = User.objects.filter(company=company, is_active=True)
    if not is_admin_or_manager(request.user) and not is_viewing_company:
        user_branch = get_user_branch(request.user)
        if user_branch:
            employees = employees.filter(branch=user_branch)
    employees = employees.order_by('first_name', 'last_name')
    
    next_url = request.GET.get('next', f'/epa_shop/products/{product.product_code}/units/')
    
    if request.method == 'POST':
        try:
            owner_id = request.POST.get('owner_id')
            
            if not owner_id:
                messages.error(request, 'Please select an owner.')
                return render(request, 'epa_shop/unit_transfer.html', {
                    'unit': unit,
                    'product': product,
                    'product_type': product_type,
                    'employees': employees,
                    'next_url': next_url,
                    'page_title': 'Transfer Unit',
                    'page_subtitle': 'Change ownership',
                })
            
            try:
                user = User.objects.get(id=owner_id, company=company)
                owner = get_or_create_owner_from_user(user, company=company)
            except User.DoesNotExist:
                messages.error(request, 'Selected employee not found.')
                return render(request, 'epa_shop/unit_transfer.html', {
                    'unit': unit,
                    'product': product,
                    'product_type': product_type,
                    'employees': employees,
                    'next_url': next_url,
                    'page_title': 'Transfer Unit',
                    'page_subtitle': 'Change ownership',
                })
            
            unit.owner = owner
            unit.owner_name = owner.name
            unit.owner_phone = owner.phone
            unit.save()
            
            messages.success(request, f'Unit transferred to {unit.owner_name} successfully! Status remains "{unit.status}".')
            return redirect(next_url)
            
        except Exception as e:
            messages.error(request, f'Error transferring unit: {str(e)}')
    
    context = {
        'unit': unit,
        'product': product,
        'product_type': product_type,
        'employees': employees,
        'next_url': next_url,
        'page_title': 'Transfer Unit',
        'page_subtitle': 'Change ownership',
    }
    return render(request, 'epa_shop/unit_transfer.html', context)


# ============================================
# UNIT REVERSE SALE
# ============================================

@login_required
def unit_reverse_sale(request, sale_id):
    """Reverse a sale and return items to inventory."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # --- Resolve sale by pk OR company_sale_id ---
    sale = None
    if str(sale_id).isdigit():
        sale = Sale.objects.filter(id=int(sale_id), company=company).first()
    if not sale:
        sale = Sale.objects.filter(company_sale_id=sale_id, company=company).first()
    if not sale:
        raise Http404(f'Sale "{sale_id}" not found.')

    is_authorized = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    if not is_authorized:
        messages.error(request, 'Only admins and managers can reverse sales.')
        return redirect('/epa_shop/sales/')

    next_url = request.GET.get('next', '/epa_shop/units/phones/')

    if request.method == 'POST':
        try:
            from apps.epa_shop.utils import record_stock_movement  # already imported at top
            from django.contrib.contenttypes.models import ContentType
            from .models import BranchStock

            with transaction.atomic():
                locked_sale = Sale.objects.select_for_update().get(pk=sale.pk)

                if locked_sale.payment_status == 'refunded':
                    messages.error(request, 'This sale has already been reversed.')
                    return redirect(next_url)

                sale_items = SaleItem.objects.filter(sale=locked_sale).select_related('unit')
                reversed_count = 0

                for sale_item in sale_items:
                    qty = sale_item.quantity or 1
                    if qty <= 0:
                        qty = 1

                    # --- A. Restore unit to available ---
                    if sale_item.unit:
                        unit = sale_item.unit
                        unit.status = 'available'
                        unit.owner = None
                        unit.owner_name = ''
                        unit.owner_phone = ''
                        unit.sold_date = None
                        unit.save(update_fields=[
                            'status', 'owner', 'owner_name', 'owner_phone', 'sold_date',
                        ])

                    # --- B. Restock product + BranchStock ---
                    product = sale_item.item
                    if product:
                        previous_quantity = product.total_quantity_in_stock or 0

                        # Determine the branch: prefer the unit's branch, else sale.branch
                        branch = locked_sale.branch
                        if sale_item.unit and getattr(sale_item.unit, 'branch_id', None):
                            branch = sale_item.unit.branch

                        # Unit-tracked product (Phone / Electronic): recompute total from available units
                        if hasattr(product, 'units'):
                            new_total = product.units.filter(status='available').count()
                            product.total_quantity_in_stock = new_total
                        else:
                            # Accessory — increment stored total by qty
                            product.total_quantity_in_stock = previous_quantity + qty

                        product.save(update_fields=['total_quantity_in_stock'])

                        # Update BranchStock for this branch
                        if branch is not None:
                            ct = ContentType.objects.get_for_model(product)
                            bs, _ = BranchStock.objects.get_or_create(
                                company=product.company,
                                branch=branch,
                                content_type=ct,
                                object_id=product.id,
                                defaults={'quantity_in_stock': 0},
                            )
                            bs.quantity_in_stock = max(0, (bs.quantity_in_stock or 0) + qty)
                            bs.save(update_fields=['quantity_in_stock'])

                        # Log stock movement
                        record_stock_movement(
                            product=product,
                            movement_type='return',
                            quantity=qty,
                            previous_quantity=previous_quantity,
                            new_quantity=product.total_quantity_in_stock,
                            branch=branch,
                            unit=sale_item.unit,
                            reference_id=f'SALE-REVERSE-{locked_sale.id}',
                            reference_model='Sale',
                            notes=f'Sale #{locked_sale.company_sale_id} reversed',
                            performed_by=request.user,
                        )

                    reversed_count += 1

                # Mark the sale as refunded
                locked_sale.payment_status = 'refunded'
                locked_sale.save(update_fields=['payment_status'])

            messages.success(
                request,
                f'Sale #{sale.company_sale_id} reversed successfully! '
                f'{reversed_count} item(s) returned to inventory.'
            )
            return redirect(next_url)

        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, f'ERROR: {str(e)}')
            return redirect(next_url)


    context = {
        'sale': sale,
        'sale_items': sale.items.all(),
        'next_url': next_url,
        'page_title': 'Reverse Sale',
        'page_subtitle': f'Confirm reversal of sale #{sale.company_sale_id}',
    }
    return render(request, 'epa_shop/sale_reverse.html', context)

# ============================================
# SALE RECEIPT
# ============================================

@login_required
def sale_receipt(request, sale_id):
    """View sale receipt"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    sale = get_object_or_404(Sale, id=sale_id, company=company)
    
    if not is_viewing_company:
        if is_agent(request.user):
            if sale.sold_by != request.user:
                messages.error(request, 'You do not have permission to view this receipt.')
                return redirect('/epa_shop/sales/')
        elif not is_admin_or_manager(request.user):
            user_branch = get_user_branch(request.user)
            if user_branch and sale.branch and sale.branch.id != user_branch.id:
                messages.error(request, 'You do not have permission to view receipts from other branches.')
                return redirect('/epa_shop/sales/')
    
    items = SaleItem.objects.filter(sale=sale)
    
    context = {
        'sale': sale,
        'items': items,
        'page_title': f'Receipt #{sale.id}',
        'page_subtitle': 'Sale receipt',
    }
    return render(request, 'epa_shop/receipt.html', context)


# ============================================
# ALL PHONE UNITS
# ============================================

@login_required
def all_phone_units(request):
    """View all phone units (IMEI numbers) across all products"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    units = Unit.objects.filter(
        phone__company=company,
        phone__is_active=True
    ).select_related('smartphone', 'featurephone', 'branch').order_by('-created_at')
    
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)
    
    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        # Attach sale data
        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None
    
    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()
    
    # 👇 FETCH BRANCHES FOR THE DROPDOWN
    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')
    
    context = {
        'units': units,
        'branches': branches,       # 👈 Added
        'unit_type': 'Smartphone',
        'unit_label': 'IMEI',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'Smartphone Units (IMEI)',
        'page_subtitle': 'All IMEI numbers across all phone products',
    }
    return render(request, 'epa_shop/all_units.html', context)


# ============================================
# ALL ELECTRONIC UNITS
# ============================================

@login_required
def all_electronic_units(request):
    """View all electronic units (Serial numbers) across all products"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    units = Unit.objects.filter(
        electronic__company=company,
        electronic__is_active=True
    ).select_related('electronic', 'branch').order_by('-created_at')
    
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner, status='available')
            else:
                units = units.none()
        else:
            units = filter_units_by_user_access(units, request.user)
    
    for unit in units:
        if unit.updated_at:
            delta = timezone.now() - unit.updated_at
            unit.days_since_update = delta.days
        else:
            unit.days_since_update = 0

        # Attach sale data
        sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
        unit.sale = sale_item.sale if sale_item else None
    
    total_units = units.count()
    available_units = units.filter(status='available').count()
    sold_units = units.filter(status='sold').count()
    reserved_units = units.filter(status='reserved').count()
    repair_units = units.filter(status='repair').count()
    
    # 👇 FETCH BRANCHES FOR THE DROPDOWN
    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')
    
    context = {
        'units': units,
        'branches': branches,       # 👈 Added
        'unit_type': 'Electronic',
        'unit_label': 'Serial',
        'total_units': total_units,
        'available_units': available_units,
        'sold_units': sold_units,
        'reserved_units': reserved_units,
        'repair_units': repair_units,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': 'Electronic Units (Serial)',
        'page_subtitle': 'All serial numbers across all electronic products',
    }
    return render(request, 'epa_shop/all_units.html', context)


# ============================================
# UNIT DELETE
# ============================================

@login_required
def unit_delete(request, product_code, identifier):
    """Delete a specific IMEI/Serial unit using product code"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    unit = get_object_or_404(Unit, identifier=identifier)
    
    product = None
    product_type = None
    if unit.smartphone_id:
        product = unit.smartphone
        product_type = 'Smartphone'
    elif unit.featurephone_id:
        product = unit.featurephone
        product_type = 'FeaturePhone'
    elif unit.electronic_id:
        product = unit.electronic
        product_type = 'Electronic'
    
    if not product or product.company != company:
        messages.error(request, 'You do not have permission to delete this unit.')
        return redirect('/epa_shop/products/')
    
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if not owner or unit.owner != owner:
                messages.error(request, 'You do not have permission to delete this unit.')
                return redirect('/epa_shop/products/')
        elif not is_admin_or_manager(request.user):
            user_branch = get_user_branch(request.user)
            product_branch = product.branch if product else None
            if user_branch and product_branch and product_branch.id != user_branch.id:
                messages.error(request, 'You do not have permission to delete units from other branches.')
                return redirect('/epa_shop/products/')
    
    if product.product_code != product_code:
        messages.error(request, 'Product code mismatch.')
        return redirect('/epa_shop/products/')
    
    if request.method == 'POST':
        identifier_value = unit.identifier
        product_code_value = product.product_code
        product_type_value = product_type
        
        unit.delete()
        
        if product.total_quantity_in_stock > 0:
            product.total_quantity_in_stock -= 1
            product.save()
        
        messages.success(request, f'Unit "{identifier_value}" removed successfully!')
        
        if product_type_value == 'Smartphone':
            return redirect('/epa_shop/units/smartphones/')
        elif product_type_value == 'FeaturePhone':
            return redirect('/epa_shop/units/featurephones/')
        elif product_type_value == 'Electronic':
            return redirect('/epa_shop/units/electronics/')
        else:
            return redirect(f'/epa_shop/products/{product_code_value}/')
    
    context = {
        'unit': unit,
        'product': product,
        'product_type': product_type,
        'product_code': product_code,
        'page_title': 'Delete Unit',
        'page_subtitle': f'Confirm deletion of {identifier}',
    }
    return render(request, 'epa_shop/unit_delete_confirm.html', context)


# ============================================
# SCANNER LOOKUP - Find product by IMEI/Serial/Barcode
# ============================================

@login_required
def scanner_lookup(request):
    """
    AJAX endpoint for barcode scanner.
    Searches Units by IMEI, then falls back to Product SKU/Barcode.
    """
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        return JsonResponse({'success': False, 'error': 'No active company selected.'}, status=400)
    
    query = (request.GET.get('q') or '').strip()
    if not query:
        return JsonResponse({'success': False, 'error': 'No search value provided.'}, status=400)
    
    # ---------- 1. Look up as a Unit (IMEI/Serial) ----------
    unit = Unit.objects.filter(identifier__iexact=query).select_related(
        'phone', 'electronic', 'owner', 'branch'
    ).first()
    
    if unit:
        product = unit.smartphone or unit.featurephone or unit.electronic
        if product and product.company_id == company.id:
            # Branch Check
            if not is_viewing_company:
                if is_agent(request.user):
                    owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
                    if not owner or unit.owner != owner:
                        return JsonResponse({'success': False, 'error': 'Permission denied.'}, status=403)
                elif is_cashier(request.user) and request.user.branch:
                    if unit.branch != request.user.branch:
                        return JsonResponse({'success': False, 'error': 'Unit is not in your branch.'}, status=403)

            product_type = (
                'Smartphone' if unit.smartphone_id
                else 'FeaturePhone' if unit.featurephone_id
                else 'Electronic'
            )
            sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
            
            return JsonResponse({
                'success': True,
                'match_type': 'unit',
                'unit': {
                    'id': unit.id,
                    'identifier': unit.identifier,
                    'unit_type': unit.unit_type,
                    'status': unit.status,
                    'owner_name': unit.owner_name or (unit.owner.name if unit.owner else ''),
                    'owner_phone': unit.owner_phone or (unit.owner.phone if unit.owner else ''),
                },
                'product': {
                    'id': product.id,
                    'pk': product.id,
                    'kind': (
                        'smartphone' if unit.smartphone_id
                        else 'featurephone' if unit.featurephone_id
                        else 'electronic'
                    ),
                    'product_code': product.product_code,
                    'name': product.display_name,
                    'brand': getattr(product, 'brand', ''),
                    'model': getattr(product, 'model', None) or getattr(product, 'model_number', ''),
                    'type': product_type,
                    'stock': product.total_quantity_in_stock,
                    'selling_price': float(product.selling_price),
                    'best_price': float(product.best_price) if product.best_price else 0,
                    'purchase_price': float(product.purchase_price),
                    'image': product.image_url,
                    'detail_url': f'/epa_shop/products/{product.product_code}/',
                },
                'sale': {'id': sale_item.sale.id, 'company_sale_id': sale_item.sale.company_sale_id} if sale_item else None,
            })
    
    # ---------- 2. Look up as a Product (SKU/Barcode) ----------
    product = None
    product_type = None
    
    # Try Barcode first
    for model_cls, type_label in [(Smartphone, 'Smartphone'), (FeaturePhone, 'FeaturePhone'), (Electronic, 'Electronic'), (Accessory, 'Accessory')]:
            obj = model_cls.objects.filter(company=company, barcode__iexact=query).first()
            if obj:
                product = obj
                product_type = type_label
                break
    
    # If no barcode match, try SKU (product_code) 👈 THIS FIXES 00002
    if not product:
        product, product_type = get_product_by_code(company, query)
    
    if product:
        # Branch Check for Accessories/Products
        if not is_viewing_company and is_cashier(request.user) and request.user.branch:
            if product_type == 'Accessory':
                # Check if it has stock in the cashier's branch
                stock_obj = product.stock_at(request.user.branch)
                if not stock_obj or stock_obj.quantity_in_stock <= 0:
                    return JsonResponse({'success': False, 'error': f'{product.name} is out of stock in your branch.'}, status=403)
            else:
                # For phones/electronics, check if there are available units in the branch
                if product_type == 'Smartphone':
                    has_units = Unit.objects.filter(smartphone=product, branch=request.user.branch, status='available').exists()
                elif product_type == 'FeaturePhone':
                    has_units = Unit.objects.filter(featurephone=product, branch=request.user.branch, status='available').exists()
                else:  # Electronic
                    has_units = Unit.objects.filter(electronic=product, branch=request.user.branch, status='available').exists()
                    
                if not has_units:
                    return JsonResponse({'success': False, 'error': f'{product.name} is out of stock in your branch.'}, status=403)

        return JsonResponse({
            'success': True,
            'match_type': 'product',
            'product': {
                'id': product.id,
                'pk': product.id,
                'kind': product_type.lower(),
                'product_code': product.product_code,
                'name': product.display_name,
                'brand': getattr(product, 'brand', ''),
                'model': getattr(product, 'model', None) or getattr(product, 'model_number', ''),
                'type': product_type,
                'stock': product.total_quantity_in_stock,
                'selling_price': float(product.selling_price),
                'best_price': float(product.best_price) if product.best_price else 0,
                'purchase_price': float(product.purchase_price),
                'image': product.image_url,
                'detail_url': f'/epa_shop/products/{product.product_code}/',
            },
            'unit': None,
            'sale': None,
        })
    
    return JsonResponse({'success': False, 'error': f'No product or unit found for "{query}".'}, status=404)

# ============================================
# PRODUCT LIST WITH PAGINATION
# ============================================

LOW_STOCK_THRESHOLD = 2  # fallback when no BranchStock row exists



@login_required
def product_list(request):
    """List all products with proper data from database."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # ---------- Role flags ----------
    is_admin = is_admin_or_manager(request.user) or is_viewing_company
    user_branch = get_user_branch(request.user)

    # ---------- Branch Filter Logic ----------
    branch_id = request.GET.get('branch', '').strip()
    selected_branch = None
    if branch_id and branch_id.isdigit():
        selected_branch = Branch.objects.filter(id=int(branch_id), company=company).first()

    # If no specific branch selected, but user is restricted (cashier/staff), force their branch
    if not selected_branch and not is_admin and user_branch:
        selected_branch = user_branch

    all_products = []

    # ------------------------------------------------------------
    # Helper: resolve the minimum-stock level for a product
    # ------------------------------------------------------------
    def _min_level_for(product, branch=None):
        ct = ContentType.objects.get_for_model(product)
        qs = BranchStock.objects.filter(
            company=company,
            content_type=ct,
            object_id=product.id,
        )
        if branch is not None:
            qs = qs.filter(branch=branch)
        bs = qs.first()
        if bs and bs.minimum_stock_level is not None:
            return int(bs.minimum_stock_level)
        return LOW_STOCK_THRESHOLD

    # ------------------------------------------------------------
    # Helper: classify stock into out/low flags
    # ------------------------------------------------------------
    def _stock_flags(stock, product, branch=None):
        ct = ContentType.objects.get_for_model(product)
        qs = BranchStock.objects.filter(
            company=company, content_type=ct, object_id=product.id,
        )
        if branch is not None:
            qs = qs.filter(branch=branch)
        bs = qs.order_by('-minimum_stock_level').first()
        min_level = (
            int(bs.minimum_stock_level)
            if bs and bs.minimum_stock_level is not None
            else LOW_STOCK_THRESHOLD
        )
        return {
            'is_out_of_stock': stock <= 0,
            'is_low_stock': 0 < stock <= min_level,
            'min_stock_level': min_level,
        }

    # ------------------------------------------------------------
    # Helper: get AVAILABLE stock for the selected branch
    # (or company-wide if no branch selected)
    # ------------------------------------------------------------
    def get_stock(product, product_type):
        if selected_branch:
            if product_type in ('Smartphone', 'FeaturePhone', 'Electronic'):
                if product_type == 'Smartphone':
                    return Unit.objects.filter(
                        smartphone=product, branch=selected_branch, status='available'
                    ).count()
                if product_type == 'FeaturePhone':
                    return Unit.objects.filter(
                        featurephone=product, branch=selected_branch, status='available'
                    ).count()
                return Unit.objects.filter(
                    electronic=product, branch=selected_branch, status='available'
                ).count()
            # Accessory — per-branch quantity
            stock_obj = product.stock_at(selected_branch)
            return stock_obj.quantity_in_stock if stock_obj else 0

        # No branch selected → company-wide
        if product_type in ('Smartphone', 'FeaturePhone', 'Electronic'):
            if product_type == 'Smartphone':
                return Unit.objects.filter(smartphone=product, status='available').count()
            if product_type == 'FeaturePhone':
                return Unit.objects.filter(featurephone=product, status='available').count()
            return Unit.objects.filter(electronic=product, status='available').count()

        # Accessory — sum across all branches
        ct = ContentType.objects.get_for_model(product)
        agg = BranchStock.objects.filter(
            company=company, content_type=ct, object_id=product.id
        ).aggregate(
            total=__import__('django.db.models', fromlist=['Sum']).Sum('quantity_in_stock')
        )
        return agg['total'] or 0

    # ---------- Electronics ----------
    for item in Electronic.objects.filter(company=company):
        stock = get_stock(item, 'Electronic')
        total_units = Unit.objects.filter(electronic=item).count()
        flags = _stock_flags(stock, item, branch=selected_branch)

        all_products.append({
            'id': item.id,
            'pk': item.id,
            'kind': 'electronic',
            'product_code': item.product_code or '-',
            'display_id': item.product_code or f"E{item.id}",
            'name': item.display_name,
            'type': 'Electronic',
            'brand': item.brand or '-',
            'model': item.model_number or '-',
            'specs': f"{item.ram} {item.storage}".strip() or '-',
            'stock': stock,
            'all_units': total_units,
            'is_out_of_stock': flags['is_out_of_stock'],
            'is_low_stock': flags['is_low_stock'],
            'min_stock_level': flags['min_stock_level'],
            'purchase_price': float(item.purchase_price),
            'selling_price': float(item.selling_price),
            'best_price': float(item.best_price) if item.best_price else 0,
            'is_active': item.is_active,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        })

    # ---------- Smartphones ----------
    for item in Smartphone.objects.filter(company=company):
        stock = get_stock(item, 'Smartphone')
        flags = _stock_flags(stock, item, branch=selected_branch)
        total_units = Unit.objects.filter(smartphone=item).count()

        all_products.append({
            'id': item.id,
            'pk': item.id,
            'kind': 'smartphone',
            'product_code': item.product_code or '-',
            'display_id': item.product_code or f"SM{item.id}",
            'name': item.display_name,
            'type': 'Smartphone',
            'brand': item.brand or '-',
            'model': item.model or '-',
            'specs': f"{item.ram} {item.storage_capacity}".strip() or '-',
            'stock': stock,
            'all_units': total_units,
            'is_out_of_stock': flags['is_out_of_stock'],
            'is_low_stock': flags['is_low_stock'],
            'min_stock_level': flags['min_stock_level'],
            'purchase_price': float(item.purchase_price),
            'selling_price': float(item.selling_price),
            'best_price': float(item.best_price) if item.best_price else 0,
            'is_active': item.is_active,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        })

    # ---------- Feature Phones ----------
    for item in FeaturePhone.objects.filter(company=company):
        stock = get_stock(item, 'FeaturePhone')
        flags = _stock_flags(stock, item, branch=selected_branch)
        total_units = Unit.objects.filter(featurephone=item).count()

        all_products.append({
            'id': item.id,
            'pk': item.id,
            'kind': 'featurephone',
            'product_code': item.product_code or '-',
            'display_id': item.product_code or f"FP{item.id}",
            'name': item.display_name,
            'type': 'Feature Phone',
            'brand': item.brand or '-',
            'model': item.model or '-',
            'specs': f"{item.ram} {item.storage_capacity}".strip() or '-',
            'stock': stock,
            'all_units': total_units,
            'is_out_of_stock': flags['is_out_of_stock'],
            'is_low_stock': flags['is_low_stock'],
            'min_stock_level': flags['min_stock_level'],
            'purchase_price': float(item.purchase_price),
            'selling_price': float(item.selling_price),
            'best_price': float(item.best_price) if item.best_price else 0,
            'is_active': item.is_active,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        })

    # ---------- Accessories ----------
    for item in Accessory.objects.filter(company=company):
        stock = get_stock(item, 'Accessory')
        flags = _stock_flags(stock, item, branch=selected_branch)

        all_products.append({
            'id': item.id,
            'pk': item.id,
            'kind': 'accessory',
            'product_code': item.product_code or '-',
            'display_id': item.product_code or f"A{item.id}",
            'name': item.display_name,
            'type': 'Accessory',
            'brand': item.brand or '-',
            'model': item.model or '-',
            'specs': item.accessory_type or '-',
            'stock': stock,
            'all_units': stock,
            'is_out_of_stock': flags['is_out_of_stock'],
            'is_low_stock': flags['is_low_stock'],
            'min_stock_level': flags['min_stock_level'],
            'purchase_price': float(item.purchase_price),
            'selling_price': float(item.selling_price),
            'best_price': float(item.best_price) if item.best_price else 0,
            'is_active': item.is_active,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        })

    # Sort by created_at descending (newest first)
    all_products.sort(key=lambda x: x['created_at'] or '', reverse=True)

    # ============================================================
    # STATS
    # ============================================================
    total_products = len(all_products)

    smartphone_ids = [p['id'] for p in all_products if p['type'] == 'Smartphone']
    featurephone_ids = [p['id'] for p in all_products if p['type'] == 'Feature Phone']
    electronic_ids = [p['id'] for p in all_products if p['type'] == 'Electronic']

    total_unit_items = 0
    if smartphone_ids:
        total_unit_items += Unit.objects.filter(
            smartphone_id__in=smartphone_ids, status='available'
        ).count()
    if featurephone_ids:
        total_unit_items += Unit.objects.filter(
            featurephone_id__in=featurephone_ids, status='available'
        ).count()
    if electronic_ids:
        total_unit_items += Unit.objects.filter(
            electronic_id__in=electronic_ids, status='available'
        ).count()

    total_stock_items = sum(int(p.get('stock') or 0) for p in all_products)
    total_products_value = sum(
        (float(p.get('selling_price') or 0) * int(p.get('stock') or 0))
        for p in all_products
    )

    # ---------- Low stock / out of stock stats ----------
    low_stock_count = sum(1 for p in all_products if p['is_low_stock'])
    out_of_stock_count = sum(1 for p in all_products if p['is_out_of_stock'])

    stats = {
        'total_products':       total_products,
        'total_unit_items':     total_unit_items,
        'total_stock_items':    total_stock_items,
        'total_products_value': total_products_value,
        'low_stock_count':      low_stock_count,
        'out_of_stock_count':   out_of_stock_count,
    }

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    context = {
        'all_products_json':  all_products,
        'total_count':        len(all_products),
        'stats':              stats,
        'is_admin':           is_admin,
        'user_role':          request.user.role,
        'is_viewing_company': is_viewing_company,
        'branches':           branches,
        'selected_branch':    selected_branch,
        'branch_id':          str(selected_branch.id) if selected_branch else '',
        'low_stock_threshold': LOW_STOCK_THRESHOLD,
        'page_title':         'Products',
        'page_subtitle':      'Manage your products',
    }
    return render(request, 'epa_shop/products.html', context)


@login_required
@require_POST
def update_product_prices(request, product_code):
    """AJAX endpoint to update prices directly from the product detail page."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No active company'})

    product, _ = get_product_by_code(company, product_code)
    if not product:
        return JsonResponse({'success': False, 'error': 'Product not found'})

    try:
        purchase_price = request.POST.get('purchase_price')
        selling_price = request.POST.get('selling_price')
        best_price = request.POST.get('best_price')

        if purchase_price:
            product.purchase_price = Decimal(purchase_price)
        if selling_price:
            product.selling_price = Decimal(selling_price)
        if best_price:
            product.best_price = Decimal(best_price)
        elif best_price == '':
            product.best_price = None

        product.save()
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


# ============================================
# PRODUCT DETAIL
# ============================================

@login_required
def product_detail(request, product_code):
    """View product details using product code."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    product, product_type = get_product_by_code(company, product_code)

    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')

    # ── Permission checks ─────────────────────────────────────────
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if not owner or getattr(product, 'owner', None) != owner:
                messages.error(request, 'You do not have permission to view this product.')
                return redirect('/epa_shop/products/')

        elif request.user.role in ('company_cashier', 'company_staff', 'stock_controller', 'customer_care'):
            user_branch = get_user_branch(request.user)
            if user_branch:
                has_stock_in_branch = False
                if product_type == 'Smartphone':
                    has_stock_in_branch = Unit.objects.filter(
                        smartphone=product, branch=user_branch
                    ).exists()
                elif product_type == 'FeaturePhone':
                    has_stock_in_branch = Unit.objects.filter(
                        featurephone=product, branch=user_branch
                    ).exists()
                elif product_type == 'Electronic':
                    has_stock_in_branch = Unit.objects.filter(
                        electronic=product, branch=user_branch
                    ).exists()
                else:
                    # Accessory
                    has_stock_in_branch = product.branch_stocks.filter(branch=user_branch).exists()

    # ── 1. Determine the selected branch ──────────────────────────
    all_branches_qs = Branch.objects.filter(company=company, is_active=True)
    branch_id = request.GET.get('branch')
    selected_branch = None
    if branch_id and branch_id.isdigit():
        selected_branch = all_branches_qs.filter(id=int(branch_id)).first()
    if not selected_branch and all_branches_qs.exists():
        selected_branch = all_branches_qs.first()

    # ── 2. Load units for the selected branch ─────────────────────
    units = Unit.objects.none()
    total_units = available_count = reserved_count = repair_count = sold_count = 0

    if selected_branch and product_type in ('Smartphone', 'FeaturePhone', 'Electronic'):
        if product_type == 'Smartphone':
            units = Unit.objects.filter(
                smartphone=product, branch=selected_branch
            ).order_by('-created_at')
        elif product_type == 'FeaturePhone':
            units = Unit.objects.filter(
                featurephone=product, branch=selected_branch
            ).order_by('-created_at')
        else:  # Electronic
            units = Unit.objects.filter(
                electronic=product, branch=selected_branch
            ).order_by('-created_at')

        if is_agent(request.user) and not is_viewing_company:
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            units = units.filter(owner=owner) if owner else units.none()

        total_units     = units.count()
        available_count = units.filter(status='available').count()
        reserved_count  = units.filter(status='reserved').count()
        repair_count    = units.filter(status='repair').count()
        sold_count      = units.filter(status='sold').count()

        sale_map = {
            si.unit_id: si.sale
            for si in SaleItem.objects.filter(unit__in=units).select_related('sale')
        }
        for unit in units:
            unit.sale = sale_map.get(unit.id)

    # Accessories use the BranchStock record for the count
    if product_type == 'Accessory' and selected_branch:
        stock_obj = product.stock_at(selected_branch)
        total_units = stock_obj.quantity_in_stock if stock_obj else 0

    # ── 3. Branch stock data — live counts ────────────────────────
    branches = all_branches_qs
    if not is_admin_or_manager(request.user) and not is_viewing_company:
        user_branch = get_user_branch(request.user)
        if user_branch:
            branches = branches.filter(id=user_branch.id)

    branch_stock_data = []
    actual_total_stock = 0

    for branch in branches:
        if product_type == 'Smartphone':
            live_count = Unit.objects.filter(
                smartphone=product, branch=branch, status='available'
            ).count()
        elif product_type == 'FeaturePhone':
            live_count = Unit.objects.filter(
                featurephone=product, branch=branch, status='available'
            ).count()
        elif product_type == 'Electronic':
            live_count = Unit.objects.filter(
                electronic=product, branch=branch, status='available'
            ).count()
        else:
            stock_obj = product.stock_at(branch)
            live_count = stock_obj.quantity_in_stock if stock_obj else 0

        actual_total_stock += live_count
        branch_stock_data.append({
            'id': branch.id,
            'name': branch.name,
            'code': branch.code,
            'unit_count': live_count,
            'address': branch.address,
            'phone': branch.phone,
            'has_units': live_count > 0,
            'is_primary': live_count > 0,
        })

    branch_stock_data.sort(key=lambda x: (not x['is_primary'], -x['unit_count']))

    current_branch_stock = 0
    if selected_branch:
        for b in branch_stock_data:
            if b['id'] == selected_branch.id:
                current_branch_stock = b['unit_count']
                break

    # ── 4. Discontinue guard ──────────────────────────────────────
    live_stock = actual_total_stock

    can_discontinue = (
        product.is_active
        and live_stock == 0
        and (
            is_viewing_company
            or request.user.role in (
                'super_admin', 'company_admin', 'company_manager', 'stock_controller'
            )
        )
    )

    # ── 5. Replacement-product suggestions ──────────────────────
    active_products_for_replacement = []
    if can_discontinue:
        candidate_models = (
            ('Smartphone', Smartphone),
            ('FeaturePhone', FeaturePhone),
            ('Electronic', Electronic),
            ('Accessory', Accessory),
        )
        for model_name, model in candidate_models:
            qs = model.objects.filter(company=company, is_active=True)
            if model_name == product_type:
                qs = qs.exclude(pk=product.pk)
            active_products_for_replacement.extend(
                qs.only('id', 'name', 'product_code')
            )

    # ── 6. Existing discontinuation record ────────────────────────
    discontinued_record = None
    if not product.is_active:
        discontinued_record = (
            DiscontinuedProduct.objects
            .filter(
                company=company,
                content_type=ContentType.objects.get_for_model(product),
                object_id=product.pk,
            )
            .select_related('replacement_content_type', 'discontinued_by')
            .first()
        )

    context = {
        'product': product,
        'product_type': product_type,
        'units': units,
        'unit_count': total_units,
        'available_count': available_count,
        'reserved_count': reserved_count,
        'repair_count': repair_count,
        'sold_count': sold_count,
        'branches': branch_stock_data,
        'total_available_units': actual_total_stock,
        'actual_total_stock': actual_total_stock,
        'current_branch_stock': current_branch_stock,
        'live_stock': live_stock,
        'can_discontinue': can_discontinue,
        'discontinued_record': discontinued_record,
        'active_products_for_replacement': active_products_for_replacement,
        'product_code': product.product_code,
        'is_viewing_company': is_viewing_company,
        'selected_branch_id': selected_branch.id if selected_branch else None,
        'page_title': f'Product: {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
    }
    return render(request, 'epa_shop/product_detail.html', context)


# ============================================
# PRODUCT CREATE
# ============================================

@login_required
def product_create(request):
    """Create a new product - checks for duplicates first.
    Branch is optional unless stock/units are being added.
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(
            request,
            'You do not have permission to create products. Only administrators and stock controllers can manage products.'
        )
        return redirect('/epa_shop/products/')

    branches = Branch.objects.filter(company=company, is_active=True)
    if not is_viewing_company and not request.user.is_super_admin and not request.user.is_company_admin:
        user_branch = get_user_branch(request.user)
        if user_branch:
            branches = branches.filter(id=user_branch.id)

    units_json = '[]'
    units = []

    def _render_form_with_error(error_msg, category_val='', units_list=None, units_json_val='[]'):
        messages.error(request, error_msg)
        return render(request, 'epa_shop/product_form.html', {
            'branches': branches,
            'form_data': request.POST,
            'category_value': category_val,
            'units': units_list or [],
            'units_json': units_json_val,
            'is_edit': False,
            'page_title': 'Add Product',
            'page_subtitle': 'Create a new product',
        })

    if request.method == 'POST':
        try:
            category_type = request.POST.get('category', '').strip()
            branch_id = (request.POST.get('branch') or '').strip()
            name = request.POST.get('name', '').strip()
            brand = request.POST.get('brand', '').strip()
            model = request.POST.get('model', '').strip()

            # --- Handle list fields safely (RAM, ROM, etc.) ---
            ram_list = request.POST.getlist('ram')
            ram = next((val.strip() for val in ram_list if val and val.strip()), '')

            rom_list = request.POST.getlist('rom')
            rom = next((val.strip() for val in rom_list if val and val.strip()), '')

            storage_list = request.POST.getlist('storage')
            storage = next((val.strip() for val in storage_list if val and val.strip()), '')

            if category_type == 'electronics' and not storage:
                for val in rom_list:
                    if val and val.strip():
                        storage = val.strip()
                        break

            screen_size = next((val.strip() for val in request.POST.getlist('screen_size') if val and val.strip()), '')
            color = next((val.strip() for val in request.POST.getlist('color') if val and val.strip()), '')
            battery_capacity = next((val.strip() for val in request.POST.getlist('battery_capacity') if val and val.strip()), '')

            condition = request.POST.get('condition', 'new')
            network_type = request.POST.get('network_type', '').strip()
            memory_card = request.POST.get('memory_card', 'no')
            features = request.POST.get('features', '').strip()
            device_type = request.POST.get('device_type', 'other')
            processor = request.POST.get('processor', '').strip()
            accessory_type = request.POST.get('accessory_type', 'other')
            barcode = request.POST.get('barcode', '').strip() or None

            image = request.FILES.get('product_image')

            # --- Parse units early ---
            units_data = request.POST.get('units', '[]')
            try:
                units = json.loads(units_data)
                if not isinstance(units, list):
                    units = []
            except Exception:
                units = []
            units_json = json.dumps(units)

            try:
                quantity = int(request.POST.get('quantity', 0) or 0)
            except (ValueError, TypeError):
                quantity = 0

            adding_units = category_type in ('smartphone', 'feature_phone', 'electronics') and len(units) > 0
            adding_accessory_stock = category_type == 'accessory' and quantity > 0
            needs_branch = adding_units or adding_accessory_stock

            # --- Upload to Cloudinary ---
            if category_type == 'smartphone':
                _folder_root = 'epa_shop/smartphones'
            elif category_type == 'feature_phone':
                _folder_root = 'epa_shop/featurephones'
            elif category_type == 'electronics':
                _folder_root = 'epa_shop/electronics'
            elif category_type == 'accessory':
                _folder_root = 'epa_shop/accessories'
            else:
                _folder_root = 'epa_shop/products'

            image_public_id = _upload_product_image_to_cloudinary(
                image,
                folder=f"{_folder_root}/{timezone.now().strftime('%Y/%m')}",
            )

            if image and not image_public_id:
                return _render_form_with_error(
                    'Image upload failed. Please try again or check Cloudinary credentials.',
                    category_val=category_type,
                    units_list=units,
                    units_json_val=units_json,
                )

            try:
                purchase_price = Decimal(str(request.POST.get('purchase_price', 0) or 0))
            except Exception:
                purchase_price = Decimal('0')

            try:
                selling_price = Decimal(str(request.POST.get('selling_price', 0) or 0))
            except Exception:
                selling_price = Decimal('0')

            try:
                best_price = Decimal(str(request.POST.get('best_price', 0) or 0))
            except Exception:
                best_price = Decimal('0')

            # ------------------------------------------------------------
            # VALIDATIONS
            # ------------------------------------------------------------
            if not category_type:
                return _render_form_with_error(
                    'Please select a category.',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            if not brand:
                return _render_form_with_error(
                    'Brand is required.',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            if not model:
                return _render_form_with_error(
                    'Model is required.',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            branch = None
            if needs_branch:
                if not branch_id:
                    return _render_form_with_error(
                        'Please select a branch because you are adding stock/units.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )
                try:
                    branch = Branch.objects.get(id=branch_id, company=company, is_active=True)
                except Branch.DoesNotExist:
                    return _render_form_with_error(
                        'Selected branch is invalid or inactive.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )
            else:
                if branch_id:
                    try:
                        branch = Branch.objects.get(id=branch_id, company=company, is_active=True)
                    except Branch.DoesNotExist:
                        branch = None

            if purchase_price <= 0:
                return _render_form_with_error(
                    'Buying price must be greater than 0.',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            if selling_price <= 0:
                return _render_form_with_error(
                    'Selling price must be greater than 0.',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            # Category-specific validations
            if category_type == 'smartphone':
                if not ram:
                    return _render_form_with_error(
                        'RAM is required for smartphones.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )
                if not rom:
                    return _render_form_with_error(
                        'Storage (ROM) is required for smartphones.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )

            elif category_type == 'electronics':
                if not ram:
                    return _render_form_with_error(
                        'RAM is required for electronics.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )
                if not storage:
                    return _render_form_with_error(
                        'Storage is required for electronics.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )
                if not processor:
                    return _render_form_with_error(
                        'Processor is required for electronics.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )

            elif category_type == 'accessory':
                if not accessory_type or accessory_type == '':
                    return _render_form_with_error(
                        'Accessory type is required.',
                        category_val=category_type, units_list=units, units_json_val=units_json,
                    )

            # ------------------------------------------------------------
            # Duplicate detection
            # ------------------------------------------------------------
            existing_product = None
            existing_product_type = None

            if category_type == 'smartphone':
                existing = Smartphone.objects.filter(
                    company=company, brand__iexact=brand, model__iexact=model,
                    ram=ram, storage_capacity=rom, is_active=True
                ).first()
                if existing:
                    existing_product = existing
                    existing_product_type = 'Smartphone'

            elif category_type == 'feature_phone':
                existing = FeaturePhone.objects.filter(
                    company=company, brand__iexact=brand, model__iexact=model,
                    is_active=True
                ).first()
                if existing:
                    existing_product = existing
                    existing_product_type = 'FeaturePhone'

            elif category_type == 'electronics':
                existing = Electronic.objects.filter(
                    company=company, brand__iexact=brand, model_number__iexact=model,
                    ram=ram, storage=storage, processor=processor, is_active=True
                ).first()
                if existing:
                    existing_product = existing
                    existing_product_type = 'Electronic'

            elif category_type == 'accessory':
                existing = Accessory.objects.filter(
                    company=company, brand__iexact=brand, model__iexact=model,
                    accessory_type=accessory_type, is_active=True
                ).first()
                if existing:
                    existing_product = existing
                    existing_product_type = 'Accessory'

            # If existing, add stock to this branch
            if existing_product and existing_product_type:
                from apps.epa_shop.services.stock import receive_stock

                added_count = 0
                skipped_count = 0

                if existing_product_type in ['Smartphone', 'FeaturePhone', 'Electronic']:
                    if units:
                        if not branch:
                            return _render_form_with_error(
                                'Please select a branch because you are adding units.',
                                category_val=category_type, units_list=units, units_json_val=units_json,
                            )
                        for unit_data in units:
                            identifier = unit_data.get('identifier', '').strip()
                            status = unit_data.get('status', 'available')
                            if not identifier:
                                continue
                            if Unit.objects.filter(identifier=identifier, unit_type='imei').exists():
                                skipped_count += 1
                                continue

                            if existing_product_type == 'Smartphone':
                                Unit.objects.create(
                                    smartphone=existing_product, identifier=identifier,
                                    unit_type='imei', status=status, branch=branch
                                )
                            elif existing_product_type == 'FeaturePhone':
                                Unit.objects.create(
                                    featurephone=existing_product, identifier=identifier,
                                    unit_type='imei', status=status, branch=branch
                                )
                            else:  # Electronic
                                Unit.objects.create(
                                    electronic=existing_product, identifier=identifier,
                                    unit_type='serial', status=status, branch=branch
                                )
                            added_count += 1

                        if added_count > 0:
                            receive_stock(
                                existing_product, branch, added_count, request.user,
                                notes="Added via Product Form"
                            )

                elif existing_product_type == 'Accessory':
                    if quantity > 0:
                        if not branch:
                            return _render_form_with_error(
                                'Please select a branch because you are adding stock.',
                                category_val=category_type, units_list=units, units_json_val=units_json,
                            )
                        receive_stock(
                            existing_product, branch, quantity, request.user,
                            notes="Added via Product Form"
                        )
                        added_count = quantity

                if added_count > 0:
                    msg = f'✅ Product "{existing_product.name}" already exists (Code: {existing_product.product_code}). '
                    msg += f'Added {added_count} new unit(s) to {branch.name} branch.'
                    if skipped_count > 0:
                        msg += f' {skipped_count} identifier(s) already existed and were skipped.'
                    messages.success(request, msg)
                else:
                    if skipped_count > 0:
                        messages.warning(
                            request,
                            f'All {skipped_count} identifier(s) already exist. No new units added.'
                        )
                    else:
                        messages.info(
                            request,
                            'No new units/stock to add. The product already exists.'
                        )

                return redirect('/epa_shop/products/')

            # ------------------------------------------------------------
            # Create NEW product
            # ------------------------------------------------------------
            if not name or name.strip() == '':
                if category_type == 'smartphone':
                    name = f"{brand} {model} {rom} {ram}".strip()
                elif category_type == 'feature_phone':
                    name = f"{brand} {model}".strip()
                    if network_type:
                        name += f" ({network_type.upper()})"
                elif category_type == 'electronics':
                    name = f"{brand} {model} {ram} {storage}".strip()
                elif category_type == 'accessory':
                    name = f"{brand} {model} {accessory_type}".strip()
                else:
                    name = f"{brand} {model}".strip()

            category_map = {
                'smartphone': 'phones',
                'feature_phone': 'phones',
                'electronics': 'electronics',
                'accessory': 'accessories'
            }
            category_type_db = category_map.get(category_type, 'other')

            category = Category.objects.filter(company=company, category_type=category_type_db).first()
            if not category:
                category = Category.objects.create(
                    company=company,
                    name=category_type.replace('_', ' ').title(),
                    category_type=category_type_db,
                    is_active=True
                )

            owner = get_or_create_owner_from_user(request.user, company=company)

            from apps.epa_shop.services.stock import receive_stock

            if category_type == 'smartphone':
                product = Smartphone.objects.create(
                    company=company, category=category,
                    name=name, brand=brand, model=model, imei=None, barcode=barcode,
                    color=color or '', storage_capacity=rom, ram=ram,
                    screen_size=screen_size or '', battery_capacity=battery_capacity or '',
                    condition=condition, purchase_price=purchase_price,
                    selling_price=selling_price, best_price=best_price,
                    image=image_public_id, owner=owner,
                    network_type=network_type or None,
                    memory_card=memory_card,
                    features=features or None,
                )

                if units:
                    for unit_data in units:
                        Unit.objects.create(
                            smartphone=product, identifier=unit_data['identifier'],
                            unit_type='imei', status=unit_data.get('status', 'available'),
                            owner=owner, branch=branch
                        )
                    receive_stock(product, branch, len(units), request.user, notes="Initial Stock")

                branch_text = f" in {branch.name}" if branch else " (company-wide, no stock yet)"
                messages.success(
                    request,
                    f'✅ New Smartphone "{product.name}" created{branch_text}! Code: {product.product_code}'
                )

            elif category_type == 'feature_phone':
                product = FeaturePhone.objects.create(
                    company=company, category=category,
                    name=name, brand=brand, model=model, imei=None, barcode=barcode,
                    color=color or '',
                    storage_capacity=rom or 'N/A',
                    ram=ram or 'N/A',
                    screen_size=screen_size or '', battery_capacity=battery_capacity or '',
                    condition=condition, purchase_price=purchase_price,
                    selling_price=selling_price, best_price=best_price,
                    image=image_public_id, owner=owner,
                    network_type=network_type or None,
                    features=features or None,
                )

                if units:
                    for unit_data in units:
                        Unit.objects.create(
                            featurephone=product, identifier=unit_data['identifier'],
                            unit_type='imei', status=unit_data.get('status', 'available'),
                            owner=owner, branch=branch
                        )
                    receive_stock(product, branch, len(units), request.user, notes="Initial Stock")

                branch_text = f" in {branch.name}" if branch else " (company-wide, no stock yet)"
                messages.success(
                    request,
                    f'✅ New Feature Phone "{product.name}" created{branch_text}! Code: {product.product_code}'
                )

            elif category_type == 'electronics':
                product = Electronic.objects.create(
                    company=company, category=category,
                    name=name, brand=brand, model_number=model, serial_number=None,
                    barcode=barcode, device_type=device_type, processor=processor,
                    ram=ram, storage=storage,
                    screen_size=screen_size or '', color=color or '',
                    purchase_price=purchase_price, selling_price=selling_price,
                    best_price=best_price, image=image_public_id, owner=owner
                )

                if units:
                    for unit_data in units:
                        Unit.objects.create(
                            electronic=product, identifier=unit_data['identifier'],
                            unit_type='serial', status=unit_data.get('status', 'available'),
                            owner=owner, branch=branch
                        )
                    receive_stock(product, branch, len(units), request.user, notes="Initial Stock")

                branch_text = f" in {branch.name}" if branch else " (company-wide, no stock yet)"
                messages.success(
                    request,
                    f'✅ New Electronics "{product.name}" created{branch_text}! Code: {product.product_code}'
                )

            elif category_type == 'accessory':
                product = Accessory.objects.create(
                    company=company, category=category,
                    name=name, brand=brand, accessory_type=accessory_type,
                    model=model or '', compatible_phone_models='', barcode=barcode,
                    purchase_price=purchase_price, selling_price=selling_price,
                    best_price=best_price, image=image_public_id, owner=owner
                )

                if quantity > 0 and branch:
                    receive_stock(product, branch, quantity, request.user, notes="Initial Stock")

                branch_text = f" in {branch.name}" if branch else " (company-wide, no stock yet)"
                messages.success(
                    request,
                    f'✅ New Accessory "{product.name}" created{branch_text}! Code: {product.product_code}'
                )

            else:
                return _render_form_with_error(
                    f'Unknown category: {category_type}',
                    category_val=category_type, units_list=units, units_json_val=units_json,
                )

            return redirect('/epa_shop/products/')

        except Exception as e:
            messages.error(request, f'Error creating product: {str(e)}')
            import traceback
            traceback.print_exc()

            units_data = request.POST.get('units', '[]')
            try:
                units = json.loads(units_data)
            except Exception:
                units = []
            units_json = json.dumps(units)

            return render(request, 'epa_shop/product_form.html', {
                'branches': branches, 'form_data': request.POST,
                'category_value': request.POST.get('category', ''), 'units': units,
                'units_json': units_json, 'is_edit': False,
                'page_title': 'Add Product', 'page_subtitle': 'Create a new product',
            })

    context = {
        'branches': branches,
        'form_data': {},
        'category_value': '',
        'units': [],
        'units_json': '[]',
        'is_edit': False,
        'page_title': 'Add Product',
        'page_subtitle': 'Create a new product',
    }
    return render(request, 'epa_shop/product_form.html', context)


@login_required
def bulk_import_products(request):
    company, is_viewing_company = get_active_company(request)
    if not company or (not is_viewing_company and request.user.role not in ['super_admin', 'company_admin', 'stock_controller']):
        messages.error(request, "Permission denied.")
        return redirect('/epa_shop/products/')

    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages.error(request, "Please select an Excel or CSV file.")
            return redirect('/epa_shop/products/')

        try:
            is_csv = excel_file.name.lower().endswith('.csv')
            rows = []

            if is_csv:
                csv_file = TextIOWrapper(excel_file.file, encoding='utf-8-sig')
                reader = csv.reader(csv_file)
                next(reader, None)
                rows = list(reader)
            else:
                wb = openpyxl.load_workbook(excel_file, data_only=True)
                sheet = wb.active
                rows = list(sheet.iter_rows(min_row=2, values_only=True))

            created_count = 0
            errors = []

            with transaction.atomic():
                for row_idx, row in enumerate(rows, start=2):
                    if not row or not row[0]:
                        continue

                    category = str(row[0]).strip().lower() if len(row) > 0 else ''
                    brand = str(row[1]).strip() if len(row) > 1 and row[1] else "Generic"
                    model = str(row[2]).strip() if len(row) > 2 and row[2] else "Standard"
                    specs_str = str(row[3]).strip() if len(row) > 3 and row[3] else ""
                    purchase_price = row[4] if len(row) > 4 and row[4] else 0
                    selling_price = row[5] if len(row) > 5 and row[5] else 0
                    best_price = row[6] if len(row) > 6 and row[6] else 0
                    barcode = str(row[7]).strip() if len(row) > 7 and row[7] else None

                    ram = ""
                    storage = ""
                    processor = ""
                    color = ""

                    if specs_str:
                        parts = specs_str.split()
                        if category in ['smartphone', 'feature_phone']:
                            ram = parts[0] if len(parts) > 0 else ""
                            storage = parts[1] if len(parts) > 1 else ""
                        elif category == 'electronics':
                            ram = parts[0] if len(parts) > 0 else ""
                            storage = parts[1] if len(parts) > 1 else ""
                            processor = " ".join(parts[2:]) if len(parts) > 2 else ""
                        elif category == 'accessory':
                            color = specs_str

                    name = f"{brand} {model} {specs_str}".strip()

                    try:
                        if category == 'smartphone':
                            if Smartphone.objects.filter(
                                company=company, brand__iexact=brand, model__iexact=model,
                                ram__iexact=ram, storage_capacity__iexact=storage
                            ).exists():
                                errors.append(f"Row {row_idx}: Smartphone '{name}' already exists.")
                                continue

                            cat_obj, _ = Category.objects.get_or_create(
                                company=company, name='Phones',
                                defaults={'category_type': 'phones'}
                            )

                            Smartphone.objects.create(
                                company=company, category=cat_obj, name=name,
                                brand=brand, model=model, barcode=barcode,
                                purchase_price=Decimal(str(purchase_price)),
                                selling_price=Decimal(str(selling_price)),
                                best_price=Decimal(str(best_price)),
                                ram=ram, storage_capacity=storage,
                                color=color, condition='new'
                            )
                            created_count += 1

                        elif category == 'feature_phone':
                            if FeaturePhone.objects.filter(
                                company=company, brand__iexact=brand, model__iexact=model
                            ).exists():
                                errors.append(f"Row {row_idx}: Feature Phone '{name}' already exists.")
                                continue

                            cat_obj, _ = Category.objects.get_or_create(
                                company=company, name='Phones',
                                defaults={'category_type': 'phones'}
                            )

                            FeaturePhone.objects.create(
                                company=company, category=cat_obj, name=name,
                                brand=brand, model=model, barcode=barcode,
                                purchase_price=Decimal(str(purchase_price)),
                                selling_price=Decimal(str(selling_price)),
                                best_price=Decimal(str(best_price)),
                                ram=ram or 'N/A', storage_capacity=storage or 'N/A',
                                color=color, condition='new'
                            )
                            created_count += 1

                        elif category == 'electronics':
                            if Electronic.objects.filter(
                                company=company, brand__iexact=brand, model_number__iexact=model,
                                ram__iexact=ram, storage__iexact=storage
                            ).exists():
                                errors.append(f"Row {row_idx}: Electronic '{name}' already exists.")
                                continue

                            cat_obj, _ = Category.objects.get_or_create(
                                company=company, name='Electronics',
                                defaults={'category_type': 'electronics'}
                            )

                            Electronic.objects.create(
                                company=company, category=cat_obj, name=name,
                                brand=brand, model_number=model, barcode=barcode,
                                purchase_price=Decimal(str(purchase_price)),
                                selling_price=Decimal(str(selling_price)),
                                best_price=Decimal(str(best_price)),
                                ram=ram, storage=storage, processor=processor,
                                device_type='laptop'
                            )
                            created_count += 1

                        elif category == 'accessory':
                            if Accessory.objects.filter(
                                company=company, brand__iexact=brand, model__iexact=model
                            ).exists():
                                errors.append(f"Row {row_idx}: Accessory '{name}' already exists.")
                                continue

                            cat_obj, _ = Category.objects.get_or_create(
                                company=company, name='Accessories',
                                defaults={'category_type': 'accessories'}
                            )

                            Accessory.objects.create(
                                company=company, category=cat_obj, name=name,
                                brand=brand, model=model, barcode=barcode,
                                accessory_type='phone accessory',
                                purchase_price=Decimal(str(purchase_price)),
                                selling_price=Decimal(str(selling_price)),
                                best_price=Decimal(str(best_price)),
                                compatible_phone_models=color
                            )
                            created_count += 1

                        else:
                            errors.append(f"Row {row_idx}: Unknown category '{category}'.")

                    except (InvalidOperation, ValueError):
                        errors.append(f"Row {row_idx}: Invalid price format.")
                    except Exception as e:
                        errors.append(f"Row {row_idx}: {str(e)}")

            if created_count > 0:
                messages.success(request, f"✔ Successfully imported {created_count} products!")
            if errors:
                for err in errors[:5]:
                    messages.warning(request, err)
                if len(errors) > 5:
                    messages.warning(request, f"...and {len(errors) - 5} more errors.")

            return redirect('/epa_shop/products/')

        except Exception as e:
            messages.error(request, f"Error reading file: {str(e)}")
            return redirect('/epa_shop/products/')

    return redirect('/epa_shop/products/')


@login_required
def download_product_template(request):
    """Generates a real .xlsx template for bulk importing products (with Barcode)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Products Template"

    headers = [
        'Category', 'Brand', 'Model', 'Specs',
        'Purchase Price', 'Selling Price', 'Best Price',
        'Barcode',
    ]
    ws.append(headers)

    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="4F81BD", end_color="4F81BD", fill_type="solid")

    ws.append(['smartphone',   'Apple',  'iPhone 13', '8GB 256GB',   50000, 65000, 60000, '6901234567890'])
    ws.append(['feature_phone','Nokia',  '105',       '4MB 4MB',      1500,  2000,  1800, '6901234567891'])
    ws.append(['electronics',  'HP',     '15-dw',     '16GB 512GB i7',45000, 55000, 50000, '6901234567892'])
    ws.append(['accessory',    'Oraimo', 'Type-C',    'Black Braided', 500,  1000,   800, '6901234567893'])

    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except Exception:
                pass
        adjusted_width = (max_length + 2)
        ws.column_dimensions[column].width = adjusted_width

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="products_template.xlsx"'
    wb.save(response)
    return response


@login_required
def product_export_excel(request):
    """Export the product list to a true Excel (.xlsx) file
    matching the download_product_template format."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.error(request, 'No company assigned.')
        return redirect('/dashboard/')

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Products Template"   # match template sheet name

    # Headers — exact same order as download_product_template
    headers = [
        'Category', 'Brand', 'Model', 'Specs',
        'Purchase Price', 'Selling Price', 'Best Price',
        'Barcode',
    ]
    ws.append(headers)

    # Style header row (white bold on blue, same as template)
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="4F81BD", end_color="4F81BD", fill_type="solid")

    def _num(val):
        try:
            return float(val) if val is not None else 0
        except Exception:
            return 0

    # --- Smartphones ---
    smartphones = Smartphone.objects.filter(company=company)
    if not is_viewing_company:
        smartphones = filter_by_user_access(smartphones, request.user, 'product')
    for item in smartphones:
        specs = f"{item.ram or ''} {item.storage_capacity or ''}".strip()
        ws.append([
            'smartphone',
            item.brand or '',
            item.model or '',
            specs,
            _num(item.purchase_price),
            _num(item.selling_price),
            _num(item.best_price) if item.best_price else 0,
            item.barcode or '',
        ])

    # --- Feature Phones ---
    featurephones = FeaturePhone.objects.filter(company=company)
    if not is_viewing_company:
        featurephones = filter_by_user_access(featurephones, request.user, 'product')
    for item in featurephones:
        specs = f"{item.ram or ''} {item.storage_capacity or ''}".strip()
        ws.append([
            'feature_phone',
            item.brand or '',
            item.model or '',
            specs,
            _num(item.purchase_price),
            _num(item.selling_price),
            _num(item.best_price) if item.best_price else 0,
            item.barcode or '',
        ])

    # --- Electronics ---
    electronics = Electronic.objects.filter(company=company)
    if not is_viewing_company:
        electronics = filter_by_user_access(electronics, request.user, 'product')
    for item in electronics:
        # Template expects "RAM STORAGE PROCESSOR" in Specs
        specs = f"{item.ram or ''} {item.storage or ''} {item.processor or ''}".strip()
        ws.append([
            'electronics',
            item.brand or '',
            item.model_number or '',
            specs,
            _num(item.purchase_price),
            _num(item.selling_price),
            _num(item.best_price) if item.best_price else 0,
            item.barcode or '',
        ])

    # --- Accessories ---
    accessories = Accessory.objects.filter(company=company)
    if not is_viewing_company:
        accessories = filter_by_user_access(accessories, request.user, 'product')
    for item in accessories:
        # Template example puts colour/description in Specs for accessories
        specs = item.compatible_phone_models or item.accessory_type or ''
        ws.append([
            'accessory',
            item.brand or '',
            item.model or '',
            specs,
            _num(item.purchase_price),
            _num(item.selling_price),
            _num(item.best_price) if item.best_price else 0,
            item.barcode or '',
        ])

    # Auto-adjust column widths
    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except Exception:
                pass
        ws.column_dimensions[column].width = max_length + 2

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = (
        f'attachment; filename="Products_Export_{timezone.now().strftime("%Y%m%d_%H%M")}.xlsx"'
    )
    wb.save(response)
    return response



# ============================================
# PRODUCT EDIT
# ============================================

@login_required
def product_edit(request, product_code):
    """Edit product details using product code.
    Branch is optional unless stock/units are being updated.
    Supports converting between Smartphone ↔ FeaturePhone (preserves units,
    images, stock records, sale items, and stock movements).
    """
    from django.db import transaction as _tx
    from apps.epa_shop.models import (
        ProductImage, StockMovement, SaleItem, BranchStock,
        HomepageFeaturedProduct, DiscontinuedProduct,
    )

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(
            request,
            'You do not have permission to edit products. Only administrators and stock controllers can manage products.'
        )
        return redirect('/epa_shop/products/')

    product, product_type = get_product_by_code(company, product_code)

    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')

    # ------------------------------------------------------------
    # Guard / Convert: Smartphone ↔ FeaturePhone
    # If the user changes the category from Smartphone → FeaturePhone
    # (or vice versa), re-create the product in the other table while
    # carrying over units, images, stock records, sale history, etc.
    # ------------------------------------------------------------
    if request.method == 'POST':
        new_cat = (request.POST.get('category') or '').strip()
        is_cross_convert = (
            (product_type == 'Smartphone' and new_cat == 'feature_phone')
            or (product_type == 'FeaturePhone' and new_cat == 'smartphone')
        )
        if is_cross_convert:
            new_model = FeaturePhone if new_cat == 'feature_phone' else Smartphone
            old_model = Smartphone if product_type == 'Smartphone' else FeaturePhone

            with _tx.atomic():
                # 1. Capture shared fields
                # 1. Capture shared fields
                shared = {
                    'company': product.company,
                    'category': product.category,
                    'supplier': product.supplier,
                    'name': product.name,
                    'brand': product.brand,
                    'model': product.model,
                    'imei': product.imei,
                    'color': product.color,
                    'storage_capacity': product.storage_capacity,
                    'ram': product.ram,
                    'screen_size': product.screen_size,
                    'battery_capacity': product.battery_capacity,
                    'condition': product.condition,
                    'purchase_price': product.purchase_price,
                    'selling_price': product.selling_price,
                    'best_price': product.best_price,
                    'total_quantity_in_stock': product.total_quantity_in_stock,
                    'image': product.image,
                    'warranty_period_months': product.warranty_period_months,
                    'warranty_expiry': product.warranty_expiry,
                    'owner': product.owner,
                    'network_type': product.network_type,
                    'features': product.features,
                    'is_active': product.is_active,
                    'product_code': product.product_code,
                    'barcode': product.barcode,
                }

                # Only include memory_card if the TARGET model supports it
                if hasattr(new_model, 'memory_card') and hasattr(product, 'memory_card'):
                    shared['memory_card'] = product.memory_card

                old_pk = product.pk

                # 2. Create the new row
                new_product = new_model.objects.create(**shared)

                # 3. Carry over related records
                new_ct = ContentType.objects.get_for_model(new_model)
                old_ct = ContentType.objects.get_for_model(old_model)

                # Units — swap the specific FK
                if product_type == 'Smartphone':
                    Unit.objects.filter(smartphone_id=old_pk).update(
                        featurephone_id=new_product.pk,
                        smartphone_id=None,
                        content_type=new_ct,
                        object_id=new_product.pk,
                    )
                else:
                    Unit.objects.filter(featurephone_id=old_pk).update(
                        smartphone_id=new_product.pk,
                        featurephone_id=None,
                        content_type=new_ct,
                        object_id=new_product.pk,
                    )

                # GFK tables — re-point content_type + object_id
                for Model in (ProductImage, StockMovement, SaleItem, BranchStock,
                              HomepageFeaturedProduct, DiscontinuedProduct):
                    Model.objects.filter(
                        content_type=old_ct,
                        object_id=old_pk,
                    ).update(content_type=new_ct, object_id=new_product.pk)

                # 4. Delete the old product
                product.delete()

            messages.success(
                request,
                f'Product converted to {new_model._meta.verbose_name}. '
                f'New code: {new_product.product_code}.'
            )
            return redirect(f'/epa_shop/products/{new_product.product_code}/')

    branches = Branch.objects.filter(company=company, is_active=True)
    if not is_viewing_company and not request.user.is_super_admin and not request.user.is_company_admin:
        user_branch = get_user_branch(request.user)
        if user_branch:
            branches = branches.filter(id=user_branch.id)

    # 1. Determine which branch we are viewing/editing
    branch_id = request.GET.get('branch')
    if not branch_id and branches.exists():
        branch_id = str(branches.first().id)

    current_branch = None
    if branch_id:
        current_branch = branches.filter(id=branch_id).first()

    # 2. Load stock specific to the current branch
    units = []
    units_json = '[]'
    current_quantity = 0

    if current_branch:
        stock_record = product.stock_at(current_branch)
        current_quantity = stock_record.quantity_in_stock if stock_record else 0

        if product_type == 'Smartphone':
            units = Unit.objects.filter(
                smartphone=product, branch=current_branch
            ).order_by('-created_at')
        elif product_type == 'FeaturePhone':
            units = Unit.objects.filter(
                featurephone=product, branch=current_branch
            ).order_by('-created_at')
        elif product_type == 'Electronic':
            units = Unit.objects.filter(
                electronic=product, branch=current_branch
            ).order_by('-created_at')

        units_json = json.dumps([
            {'identifier': u.identifier, 'status': u.status} for u in units
        ])

    # 3. Determine category_value based on product type
    if product_type == 'Smartphone':
        category_value = 'smartphone'
    elif product_type == 'FeaturePhone':
        category_value = 'feature_phone'
    elif product_type == 'Electronic':
        category_value = 'electronics'
    elif product_type == 'Accessory':
        category_value = 'accessory'
    else:
        category_value = ''

    if request.method == 'POST':
        try:
            category_type = request.POST.get('category', '').strip()
            name = request.POST.get('name', '').strip()
            brand = request.POST.get('brand', '').strip()
            model = request.POST.get('model', '').strip()

            ram = request.POST.get('ram', '').strip()
            rom = request.POST.get('rom', '').strip()
            screen_size = request.POST.get('screen_size', '').strip()
            color = request.POST.get('color', '').strip()
            battery_capacity = request.POST.get('battery_capacity', '').strip()
            condition = request.POST.get('condition', 'new')
            network_type = request.POST.get('network_type', '').strip()
            memory_card = request.POST.get('memory_card', 'no')
            features = request.POST.get('features', '').strip()
            device_type = request.POST.get('device_type', 'other')
            processor = request.POST.get('processor', '').strip()
            storage = request.POST.get('storage', '').strip()
            accessory_type = request.POST.get('accessory_type', 'other')
            barcode = request.POST.get('barcode', '').strip() or None

            image = request.FILES.get('product_image')

            # --- Cloudinary Image Handling ---
            if image:
                new_public_id = _upload_product_image_to_cloudinary(
                    image,
                    folder=f"epa/{product_type.lower()}s/{timezone.now().strftime('%Y/%m')}",
                )
                if not new_public_id:
                    messages.error(request, 'Image upload failed. Keeping the previous image.')
                else:
                    if product.image:
                        try:
                            _cloudinary_configure()
                            cloudinary.uploader.destroy(str(product.image.name))
                        except Exception as e:
                            print(f"⚠️ Could not delete old Cloudinary asset: {e}")
                    product.image = new_public_id

            try:
                purchase_price = Decimal(str(request.POST.get('purchase_price', 0) or 0))
            except Exception:
                purchase_price = Decimal('0')

            try:
                selling_price = Decimal(str(request.POST.get('selling_price', 0) or 0))
            except Exception:
                selling_price = Decimal('0')

            try:
                best_price = Decimal(str(request.POST.get('best_price', 0) or 0))
            except Exception:
                best_price = Decimal('0')

            try:
                quantity = int(request.POST.get('quantity', 0) or 0)
            except Exception:
                quantity = 0

            try:
                min_stock = int(request.POST.get('min_stock', 5) or 5)
            except Exception:
                min_stock = 5

            # --- VALIDATIONS ---
            if not brand:
                messages.error(request, 'Brand is required.')
                return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))
            if not model:
                messages.error(request, 'Model is required.')
                return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))
            if purchase_price <= 0:
                messages.error(request, 'Buying price must be greater than 0.')
                return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))
            if selling_price <= 0:
                messages.error(request, 'Selling price must be greater than 0.')
                return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))

            if not name:
                if product_type in ('Smartphone', 'FeaturePhone'):
                    name = f"{brand} {model} {rom} {ram}".strip()
                elif product_type == 'Electronic':
                    name = f"{brand} {model} {ram} {storage}".strip()
                else:
                    name = f"{brand} {model} {accessory_type}".strip()

            owner = get_or_create_owner_from_user(request.user, company=company)

            # --- Update Basic Product Fields (Branch independent) ---
            product.name = name
            product.brand = brand
            product.purchase_price = purchase_price
            product.selling_price = selling_price

            if hasattr(product, 'best_price'):
                product.best_price = best_price
            if hasattr(product, 'barcode'):
                product.barcode = barcode

            if product_type == 'Smartphone':
                product.model = model
                product.ram = ram or ''
                product.storage_capacity = rom or ''
                product.screen_size = screen_size or ''
                product.color = color or ''
                product.battery_capacity = battery_capacity or ''
                product.condition = condition
                product.network_type = network_type if network_type else None
                product.memory_card = memory_card
                product.features = features if features else None
                product.save()

            elif product_type == 'FeaturePhone':
                product.model = model
                product.ram = ram or 'N/A'
                product.storage_capacity = rom or 'N/A'
                product.screen_size = screen_size or ''
                product.color = color or ''
                product.battery_capacity = battery_capacity or ''
                product.condition = condition
                product.network_type = network_type if network_type else None
                product.features = features if features else None
                product.save()

            elif product_type == 'Electronic':
                product.model_number = model
                product.device_type = device_type
                product.processor = processor or ''
                product.ram = ram or ''
                product.storage = storage or ''
                product.screen_size = screen_size or ''
                product.color = color or ''
                product.save()

            elif product_type == 'Accessory':
                product.model = model or ''
                product.accessory_type = accessory_type
                product.save()

            # ============================================================
            # READ BRANCH FROM POST (fallback to GET/current_branch)
            # ============================================================
            post_branch_id = (request.POST.get('branch') or '').strip()
            target_branch = None
            if post_branch_id:
                target_branch = branches.filter(id=post_branch_id).first()
                if not target_branch:
                    target_branch = Branch.objects.filter(
                        id=post_branch_id, company=company, is_active=True
                    ).first()

            if not target_branch:
                target_branch = current_branch

            units_data = request.POST.get('units', '[]')
            try:
                new_units = json.loads(units_data)
                if not isinstance(new_units, list):
                    new_units = []
            except Exception:
                new_units = []

            from apps.epa_shop.services.stock import adjust_stock

            if product_type in ['Smartphone', 'FeaturePhone', 'Electronic']:
                if target_branch:
                    if product_type == 'Smartphone':
                        existing_units = Unit.objects.filter(
                            smartphone=product, branch=target_branch
                        )
                    elif product_type == 'FeaturePhone':
                        existing_units = Unit.objects.filter(
                            featurephone=product, branch=target_branch
                        )
                    else:
                        existing_units = Unit.objects.filter(
                            electronic=product, branch=target_branch
                        )

                    existing_identifiers = set(existing_units.values_list('identifier', flat=True))
                    new_identifiers = set([
                        u.get('identifier') for u in new_units if u.get('identifier')
                    ])

                    units_to_delete = existing_identifiers - new_identifiers
                    if units_to_delete:
                        units_to_delete_qs = existing_units.filter(identifier__in=units_to_delete)
                        deleted_count = units_to_delete_qs.count()
                        units_to_delete_qs.delete()
                        if deleted_count > 0:
                            adjust_stock(
                                product, target_branch, -deleted_count, request.user,
                                movement_type='adjustment', notes="Removed via Edit Form"
                            )

                    added_count = 0
                    for unit_data in new_units:
                        identifier = (unit_data.get('identifier') or '').strip()
                        status = unit_data.get('status', 'available')

                        if not identifier:
                            continue

                        existing_unit = existing_units.filter(identifier=identifier).first()
                        if existing_unit:
                            existing_unit.status = status
                            existing_unit.save()
                        else:
                            unit_type_value = (
                                'imei' if product_type in ('Smartphone', 'FeaturePhone') else 'serial'
                            )
                            if unit_type_value == 'imei' and Unit.objects.filter(
                                identifier=identifier, unit_type='imei'
                            ).exists():
                                continue

                            if product_type == 'Smartphone':
                                Unit.objects.create(
                                    smartphone=product, identifier=identifier,
                                    unit_type=unit_type_value, status=status,
                                    owner=owner, branch=target_branch
                                )
                            elif product_type == 'FeaturePhone':
                                Unit.objects.create(
                                    featurephone=product, identifier=identifier,
                                    unit_type=unit_type_value, status=status,
                                    owner=owner, branch=target_branch
                                )
                            else:
                                Unit.objects.create(
                                    electronic=product, identifier=identifier,
                                    unit_type=unit_type_value, status=status,
                                    owner=owner, branch=target_branch
                                )
                            added_count += 1

                    if added_count > 0:
                        adjust_stock(
                            product, target_branch, added_count, request.user,
                            movement_type='adjustment', notes="Added via Edit Form"
                        )
                else:
                    if new_units:
                        messages.error(request, 'Please select a branch for the units you are adding.')
                        return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))

            elif product_type == 'Accessory':
                if target_branch:
                    stock_record = product.stock_at(target_branch)
                    branch_current_qty = stock_record.quantity_in_stock if stock_record else 0
                    diff = quantity - branch_current_qty
                    if diff != 0:
                        adjust_stock(
                            product, target_branch, diff, request.user,
                            movement_type='adjustment', notes="Adjusted via Edit Form",
                            min_level=min_stock
                        )
                else:
                    if quantity > 0:
                        messages.error(request, 'Please select a branch for the stock you are adding.')
                        return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))

            branch_label = target_branch.name if target_branch else 'company-wide'
            messages.success(request, f'Product "{product.name}" updated successfully for {branch_label}!')
            if target_branch:
                return redirect(f'/epa_shop/products/?branch={target_branch.id}')
            return redirect('/epa_shop/products/')

        except Exception as e:
            messages.error(request, f'Error updating product: {str(e)}')
            import traceback
            traceback.print_exc()
            return redirect(request.path + (f'?branch={branch_id}' if branch_id else ''))

    context = {
        'branches': branches,
        'product': product,
        'product_type': product_type,
        'units': units,
        'units_json': units_json,
        'category_value': category_value,
        'is_edit': True,
        'current_branch_id': int(branch_id) if branch_id else None,
        'current_quantity': current_quantity,
        'page_title': f'Edit {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
        'form_data': {
            'network_type': getattr(product, 'network_type', ''),
            'features': getattr(product, 'features', ''),
            'memory_card': getattr(product, 'memory_card', 'no'),
            'phone_type': (
                'feature_phone' if product_type == 'FeaturePhone' else 'smartphone'
            ),
        }
    }
    return render(request, 'epa_shop/product_form.html', context)


# ============================================
# PRODUCT IMAGE GALLERY — ADD / DELETE
# ============================================

@login_required
@require_POST
def product_image_add(request, product_code):
    """Upload a gallery image for a product."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No active company.'}, status=400)

    if not (can_manage_product_images(request.user) or is_viewing_company):
        return JsonResponse({'success': False, 'error': 'You do not have permission.'}, status=403)

    product, product_type = get_product_by_code(company, product_code)
    if not product:
        return JsonResponse({'success': False, 'error': 'Product not found.'}, status=404)

    image_file = request.FILES.get('image')
    if not image_file:
        return JsonResponse({'success': False, 'error': 'No image file provided.'}, status=400)

    folder_root = {
        'Smartphone': 'epa_shop/smartphones',
        'Featurephone': 'epa_shop/featurephones',
        'Electronic': 'epa_shop/electronics',
        'Accessory': 'epa_shop/accessories',
    }.get(product_type, 'epa_shop/products')

    public_id = _upload_product_image_to_cloudinary(
        image_file,
        folder=f"{folder_root}/gallery/{timezone.now().strftime('%Y/%m')}",
    )
    if not public_id:
        return JsonResponse({'success': False, 'error': 'Cloudinary upload failed.'}, status=500)

    model_cls = {'Smartphone': Smartphone, 'FeaturePhone': FeaturePhone, 'Electronic': Electronic, 'Accessory': Accessory}[product_type]

    # 🔥 CRITICAL FIX: Force this new image to the front
    next_order = 0
    
    # Reset all existing images for this product to NOT primary
    ProductImage.objects.filter(
        company=company, content_type=ctype, object_id=product.id
    ).update(is_primary=False, display_order=F('display_order') + 1)

    img = ProductImage.objects.create(
        company=company,
        content_type=ctype,
        object_id=product.id,
        image=public_id,
        alt_text=request.POST.get('alt_text', '').strip()[:200],
        display_order=next_order,
        is_primary=True,  # 👈 Force new upload to be primary
        is_active=True,
    )

    return JsonResponse({
        'success': True,
        'image': {
            'id': img.id,
            'url': img.image_url,
            'alt': img.alt_text or product.name,
            'is_primary': img.is_primary,
            'display_order': img.display_order,
        },
        'message': 'Image added.',
    })


@login_required
@require_POST
def product_image_delete(request, product_code, image_id):
    """
    Delete a gallery image. Same role gate as add.
    """
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No active company.'}, status=400)

    if not (can_manage_product_images(request.user) or is_viewing_company):
        return JsonResponse(
            {'success': False, 'error': 'You do not have permission to delete images.'},
            status=403,
        )

    product, product_type = get_product_by_code(company, product_code)
    if not product:
        return JsonResponse({'success': False, 'error': 'Product not found.'}, status=404)

    model_cls = {'Smartphone': Smartphone, 'FeaturePhone': FeaturePhone, 'Electronic': Electronic, 'Accessory': Accessory}[product_type]
    ctype = ContentType.objects.get_for_model(model_cls)

    img = ProductImage.objects.filter(
        id=image_id,
        company=company,
        content_type=ctype,          # 👈 CRITICAL: scoped per model
        object_id=product.id,
    ).first()
    if not img:
        return JsonResponse({'success': False, 'error': 'Image not found.'}, status=404)

    # Best-effort Cloudinary cleanup
    try:
        _cloudinary_configure()
        cloudinary.uploader.destroy(str(img.image.name))
    except Exception as e:
        print(f"⚠️ Could not delete Cloudinary asset: {e}")

    was_primary = img.is_primary
    img.delete()

    # If we deleted the primary, promote the next image (if any)
    if was_primary:
        nxt = (
            ProductImage.objects
            .filter(
                company=company,
                content_type=ctype,      # 👈 same scope
                object_id=product.id,
                is_active=True,
            )
            .order_by('display_order', 'id')
            .first()
        )
        if nxt:
            nxt.is_primary = True
            nxt.save(update_fields=['is_primary'])

    return JsonResponse({'success': True, 'message': 'Image deleted.'})


@login_required
@require_POST
def product_image_cover_delete(request, product_code):
    """Delete the product's main cover image (and the homepage featured image if it exists)."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No active company.'}, status=400)

    if not (can_manage_product_images(request.user) or is_viewing_company):
        return JsonResponse({'success': False, 'error': 'You do not have permission.'}, status=403)

    product, product_type = get_product_by_code(company, product_code)
    if not product:
        return JsonResponse({'success': False, 'error': 'Product not found.'}, status=404)

    # 1. Clear the product's main image
    if product.image:
        try:
            _cloudinary_configure()
            cloudinary.uploader.destroy(str(product.image.name))
        except Exception as e:
            print(f"⚠️ Could not delete Cloudinary asset: {e}")
        
        product.image = None
        product.save(update_fields=['image'])

    # 2. Clear the homepage featured image (if it exists)
    from apps.epa_shop.models import HomepageFeaturedProduct
    from django.contrib.contenttypes.models import ContentType
    
    model_cls = {'Smartphone': Smartphone, 'FeaturePhone': FeaturePhone, 'Electronic': Electronic, 'Accessory': Accessory}[product_type]
    ctype = ContentType.objects.get_for_model(model_cls)
    
    featured_items = HomepageFeaturedProduct.objects.filter(
        company=company,
        content_type=ctype,
        object_id=product.id
    )
    
    for item in featured_items:
        if item.image:
            try:
                _cloudinary_configure()
                cloudinary.uploader.destroy(str(item.image.name))
            except Exception as e:
                print(f"⚠️ Could not delete homepage Cloudinary asset: {e}")
            
            item.image = None
            item.save(update_fields=['image'])

    return JsonResponse({'success': True, 'message': 'Cover image deleted.'})

# ============================================
# PRODUCT TRANSFER
# ============================================

@login_required
def product_transfer(request, product_code):
    """Transfer stock of a specific product between branches"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to transfer stock.')
        return redirect('/epa_shop/products/')

    product, product_type = get_product_by_code(company, product_code)
    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')

    # ───────────────────────────────────────────────────────
    # Compute branch stock from Unit records
    # (smartphone/featurephone/electronics) or BranchStock (accessories)
    # ───────────────────────────────────────────────────────
    branches_with_stock = []
    all_branches = Branch.objects.filter(company=company, is_active=True)

    for b in all_branches:
        if product_type == 'Smartphone':
            available_qty = Unit.objects.filter(
                smartphone=product, branch=b, status='available'
            ).count()
        elif product_type == 'FeaturePhone':
            available_qty = Unit.objects.filter(
                featurephone=product, branch=b, status='available'
            ).count()
        elif product_type == 'Electronic':
            available_qty = Unit.objects.filter(
                electronic=product, branch=b, status='available'
            ).count()
        else:  # Accessory
            stock_record = product.stock_at(b)
            available_qty = stock_record.quantity_in_stock if stock_record else 0

        if available_qty > 0:
            branches_with_stock.append({
                'branch': b,
                'quantity': available_qty,
            })

    total_branch_stock = sum(item['quantity'] for item in branches_with_stock)

    if request.method == 'POST':
        from_branch_id = request.POST.get('from_branch')
        to_branch_id = request.POST.get('to_branch')

        if not from_branch_id or not to_branch_id:
            messages.error(request, 'Please select both source and destination branches.')
        elif from_branch_id == to_branch_id:
            messages.error(request, 'Source and destination branches cannot be the same.')
        else:
            from_branch = Branch.objects.filter(id=from_branch_id, company=company).first()
            to_branch = Branch.objects.filter(id=to_branch_id, company=company).first()

            if not from_branch or not to_branch:
                messages.error(request, 'Invalid branch selected.')
            else:
                from apps.epa_shop.services.stock import initiate_transfer

                if product_type == 'Accessory':
                    try:
                        qty = int(request.POST.get('quantity', 0))
                        if qty <= 0:
                            raise ValueError("Quantity must be greater than 0.")

                        initiate_transfer(
                            product=product, from_branch=from_branch, to_branch=to_branch,
                            quantity=qty, user=request.user, notes="Initiated via Product Actions"
                        )
                        messages.success(request, f'Transfer of {qty} unit(s) initiated.')
                        return redirect(f'/epa_shop/products/{product_code}/')
                    except ValueError as e:
                        messages.error(request, str(e))
                else:
                    # Handle IMEI/Serial scanning
                    units_json = request.POST.get('selected_units', '[]')
                    try:
                        unit_identifiers = json.loads(units_json)
                    except Exception:
                        unit_identifiers = []

                    if not unit_identifiers:
                        messages.error(request, 'Please scan at least one IMEI/Serial to transfer.')
                    else:
                        success_count = 0
                        for ident in unit_identifiers:
                            # Only query the correct FK field for this product type
                            if product_type == 'Smartphone':
                                unit = Unit.objects.filter(
                                    smartphone=product,
                                    identifier=ident,
                                ).first()
                            elif product_type == 'FeaturePhone':
                                unit = Unit.objects.filter(
                                    featurephone=product,
                                    identifier=ident,
                                ).first()
                            else:  # Electronic
                                unit = Unit.objects.filter(
                                    electronic=product,
                                    identifier=ident,
                                ).first()

                            if not unit:
                                messages.warning(request, f'Unit {ident} not found.')
                                continue

                            # Ensure it's in the source branch
                            if unit.branch != from_branch:
                                messages.warning(request, f'Unit {ident} is not in {from_branch.name}.')
                                continue

                            # Move the unit to the destination branch
                            unit.branch = to_branch
                            unit.save(update_fields=['branch', 'updated_at'])
                            success_count += 1

                        if success_count > 0:
                            initiate_transfer(
                                product=product, from_branch=from_branch, to_branch=to_branch,
                                quantity=success_count, user=request.user, notes="Transferred via Product Actions"
                            )
                            messages.success(request, f'Successfully transferred {success_count} unit(s) to {to_branch.name}.')
                            return redirect(f'/epa_shop/products/{product_code}/')
                        else:
                            messages.error(request, 'No valid units were transferred.')

    context = {
        'product': product,
        'product_type': product_type,
        'branches_with_stock': branches_with_stock,
        'total_branch_stock': total_branch_stock,
        'all_branches': all_branches,
        'page_title': f'Transfer Stock - {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
    }
    return render(request, 'epa_shop/product_transfer.html', context)


# ============================================
# PRODUCT DELETE
# ============================================

@login_required
def product_delete(request, product_code):
    """Delete a product using product code"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        messages.error(request, 'You do not have permission to delete products. Only administrators and stock controllers can manage products.')
        return redirect('/epa_shop/products/')

    product, product_type = get_product_by_code(company, product_code)

    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')

    if not is_admin_or_manager(request.user) and not is_viewing_company:
        user_branch = get_user_branch(request.user)
        product_branch = product.branch if product else None
        if user_branch and product_branch and product_branch.id != user_branch.id:
            messages.error(request, 'You do not have permission to delete products from other branches.')
            return redirect('/epa_shop/products/')

    if request.method == 'POST':
        try:
            product_name = product.name

            if product_type == 'Smartphone':
                Unit.objects.filter(smartphone=product).delete()
            elif product_type == 'FeaturePhone':
                Unit.objects.filter(featurephone=product).delete()
            elif product_type == 'Electronic':
                Unit.objects.filter(electronic=product).delete()

            product.delete()
            messages.success(request, f'Product "{product_name}" deleted successfully!')
            return redirect('/epa_shop/products/')

        except Exception as e:
            messages.error(request, f'Error deleting product: {str(e)}')
            return redirect('/epa_shop/products/')

    context = {
        'product': product,
        'product_type': product_type,
        'page_title': f'Delete {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
    }
    return render(request, 'epa_shop/product_delete_confirm.html', context)



    
# ============================================
# SEARCH UNITS FOR TRANSFER
# ============================================

@login_required
def product_search_units(request):
    """Search for available units (IMEI/Serial) in a specific branch for transfers."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    query = request.GET.get('q', '').strip()
    product_id = request.GET.get('product_id')
    branch_id = request.GET.get('branch_id')

    # 👇 CHANGED THIS LINE FROM 2 TO 1
    if len(query) < 1 or not branch_id:
        return JsonResponse({'units': []})

    results = []

    # Find available units for this product in this specific branch
    units = Unit.objects.filter(
        status='available',
        identifier__icontains=query,
        branch_id=branch_id
    ).select_related('smartphone', 'featurephone', 'electronic', 'branch')

    if product_id:
        units = units.filter(
            Q(smartphone_id=product_id) |
            Q(featurephone_id=product_id) |
            Q(electronic_id=product_id)
        )

    units = units.filter(
        Q(smartphone__company=company) |
        Q(featurephone__company=company) |
        Q(electronic__company=company)
    )

    for unit in units[:20]:
        product = unit.smartphone or unit.featurephone or unit.electronic
        if not product:
            continue

        results.append({
            'identifier': unit.identifier,
            'status': unit.status,
        })

    return JsonResponse({'units': results})





# ============================================
# STOCK RESTOCK SCANNER (landing page)
# ============================================

@login_required
def stock_restock_scanner(request):
    """
    Scanner landing page for restocking.
    - User scans a barcode / types a product code / types a name
    - On match, redirect straight to the product_restock page
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # Only admins / managers / stock controllers can restock
    if not is_admin_or_manager(request.user) and not is_viewing_company \
            and not is_cashier(request.user):
        messages.error(request, 'You do not have permission to restock products.')
        return redirect('/epa_shop/products/')

    query = (request.GET.get('q') or '').strip()
    results = []
    direct_product = None

    if query:
        # ---------- 1. Exact match on barcode ----------
        for model_cls in (Smartphone, FeaturePhone, Electronic, Accessory):
            if hasattr(model_cls, 'barcode'):
                obj = model_cls.objects.filter(
                    company=company, barcode__iexact=query
                ).first()
                if obj:
                    direct_product = obj
                    break

        # ---------- 2. Exact match on product_code ----------
        if not direct_product:
            prod, _ = get_product_by_code(company, query)
            if prod:
                direct_product = prod

        # 1 & 2 → single hit, redirect straight to restock
        if direct_product:
            return redirect(f'/epa_shop/products/{direct_product.product_code}/restock/')

        # ---------- 3a. Smartphone fuzzy match ----------
        smartphone_qs = (
            Smartphone.objects
            .filter(company=company, is_active=True)
            .filter(
                Q(name__icontains=query) |
                Q(brand__icontains=query) |
                Q(model__icontains=query) |
                Q(product_code__icontains=query)
            )[:15]
        )
        for p in smartphone_qs:
            results.append({
                'pk': p.pk,
                'kind': 'smartphone',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'type_label': 'Smartphone',
                'stock': p.total_quantity_in_stock,
                'branch': '-',
            })

        # ---------- 3b. FeaturePhone fuzzy match ----------
        featurephone_qs = (
            FeaturePhone.objects
            .filter(company=company, is_active=True)
            .filter(
                Q(name__icontains=query) |
                Q(brand__icontains=query) |
                Q(model__icontains=query) |
                Q(product_code__icontains=query)
            )[:15]
        )
        for p in featurephone_qs:
            results.append({
                'pk': p.pk,
                'kind': 'featurephone',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'type_label': 'Feature Phone',
                'stock': p.total_quantity_in_stock,
                'branch': '-',
            })

        # ---------- 3c. Electronic fuzzy match ----------
        elec_qs = (
            Electronic.objects
            .filter(company=company, is_active=True)
            .filter(
                Q(name__icontains=query) |
                Q(brand__icontains=query) |
                Q(model_number__icontains=query) |
                Q(product_code__icontains=query)
            )[:15]
        )
        for p in elec_qs:
            results.append({
                'pk': p.pk,
                'kind': 'electronic',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model_number,
                'type_label': 'Electronic',
                'stock': p.total_quantity_in_stock,
                'branch': '-',
            })

        # ---------- 3d. Accessory fuzzy match ----------
        acc_qs = (
            Accessory.objects
            .filter(company=company, is_active=True)
            .filter(
                Q(name__icontains=query) |
                Q(brand__icontains=query) |
                Q(model__icontains=query) |
                Q(product_code__icontains=query)
            )[:15]
        )
        for p in acc_qs:
            results.append({
                'pk': p.pk,
                'kind': 'accessory',
                'product_code': p.product_code,
                'name': p.display_name,
                'brand': p.brand,
                'model': p.model,
                'type_label': 'Accessory',
                'stock': p.total_quantity_in_stock,
                'branch': '-',
            })

    context = {
        'query': query,
        'results': results,
        'result_count': len(results),
        'page_title': 'Stock Restock',
        'page_subtitle': 'Scan a barcode or search for a product to restock',
    }
    return render(request, 'epa_shop/stock_restock_scanner.html', context)


# ============================================
# LIVE SEARCH SUGGESTIONS (JSON API)
# ============================================

@login_required
def stock_restock_suggestions(request):
    """AJAX endpoint for live product suggestions."""
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'results': []})

    query = (request.GET.get('q') or '').strip()
    if not query:
        return JsonResponse({'results': []})

    results = []

    # 1a. Smartphones
    smartphones = (
        Smartphone.objects
        .filter(company=company, is_active=True)
        .filter(
            Q(name__icontains=query) |
            Q(brand__icontains=query) |
            Q(model__icontains=query) |
            Q(product_code__icontains=query) |
            Q(barcode__icontains=query)
        )[:5]
    )
    for p in smartphones:
        results.append({
            'kind': 'smartphone',
            'type_label': 'Smartphone',
            'name': p.display_name,
            'brand': p.brand,
            'model': p.model or '',
            'product_code': p.product_code,
            'stock': p.total_quantity_in_stock,
            'restock_url': f'/epa_shop/products/{p.product_code}/restock/'
        })

    # 1b. Feature Phones
    featurephones = (
        FeaturePhone.objects
        .filter(company=company, is_active=True)
        .filter(
            Q(name__icontains=query) |
            Q(brand__icontains=query) |
            Q(model__icontains=query) |
            Q(product_code__icontains=query) |
            Q(barcode__icontains=query)
        )[:5]
    )
    for p in featurephones:
        results.append({
            'kind': 'featurephone',
            'type_label': 'Feature Phone',
            'name': p.display_name,
            'brand': p.brand,
            'model': p.model or '',
            'product_code': p.product_code,
            'stock': p.total_quantity_in_stock,
            'restock_url': f'/epa_shop/products/{p.product_code}/restock/'
        })

    # 2. Electronics
    electronics = (
        Electronic.objects
        .filter(company=company, is_active=True)
        .filter(
            Q(name__icontains=query) |
            Q(brand__icontains=query) |
            Q(model_number__icontains=query) |
            Q(product_code__icontains=query) |
            Q(barcode__icontains=query)
        )[:5]
    )
    for p in electronics:
        results.append({
            'kind': 'electronic',
            'type_label': 'Electronic',
            'name': p.display_name,
            'brand': p.brand,
            'model': p.model_number or '',
            'product_code': p.product_code,
            'stock': p.total_quantity_in_stock,
            'restock_url': f'/epa_shop/products/{p.product_code}/restock/'
        })

    # 3. Accessories
    accessories = (
        Accessory.objects
        .filter(company=company, is_active=True)
        .filter(
            Q(name__icontains=query) |
            Q(brand__icontains=query) |
            Q(model__icontains=query) |
            Q(product_code__icontains=query) |
            Q(barcode__icontains=query)
        )[:5]
    )
    for p in accessories:
        results.append({
            'kind': 'accessory',
            'type_label': 'Accessory',
            'name': p.display_name,
            'brand': p.brand,
            'model': p.model or '',
            'product_code': p.product_code,
            'stock': p.total_quantity_in_stock,
            'restock_url': f'/epa_shop/products/{p.product_code}/restock/'
        })

    # Sort and limit to top 5 overall
    results = results[:5]

    return JsonResponse({'results': results})




# ============================================
# PRODUCT RESTOCK
# ============================================
@login_required
def product_restock(request, product_code):
    """Restock a product using product code"""
    from apps.epa_shop.services.stock import receive_stock
    from apps.companies.models import Branch

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    product, product_type = get_product_by_code(company, product_code)
    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')

    # ------------------------------------------------------------
    # Existing units — ONLY for unit-tracked products.
    # Accessories are quantity-based, so there are no Unit rows.
    # ------------------------------------------------------------
    existing_units = []
    if product_type == 'Smartphone':
        existing_units = Unit.objects.filter(smartphone=product).order_by('-created_at')
    elif product_type == 'FeaturePhone':
        existing_units = Unit.objects.filter(featurephone=product).order_by('-created_at')
    elif product_type == 'Electronic':
        existing_units = Unit.objects.filter(electronic=product).order_by('-created_at')
    # Accessory → leave existing_units = []

    if request.method == 'POST':
        try:
            # 1. Get Branch from the dropdown (or fallback)
            branch_id = request.POST.get('branch_id')
            branch = Branch.objects.filter(id=branch_id, company=company).first()

            if not branch:
                branch = Branch.objects.filter(company=company, is_active=True).first()

            if not branch:
                messages.error(request, "No active branches found for this company. Cannot restock.")
                return redirect(request.path)

            # 2. Parse Prices
            def _parse_dec(raw):
                raw = (raw or '').strip()
                try:
                    return Decimal(raw) if raw else None
                except InvalidOperation:
                    return None

            new_purchase = _parse_dec(request.POST.get('purchase_price'))
            new_selling = _parse_dec(request.POST.get('selling_price'))
            new_best = _parse_dec(request.POST.get('best_price'))

            if request.POST.get('best_price_cleared') == '1':
                product.best_price = None
            elif new_best is not None:
                product.best_price = new_best
            if new_purchase is not None:
                product.purchase_price = new_purchase
            if new_selling is not None:
                product.selling_price = new_selling

            added_count = 0

            # 3. Handle Phones/Electronics
            if product_type in ['Smartphone', 'FeaturePhone', 'Electronic']:
                identifiers_to_add = set()

                # A. Check if a file was uploaded
                excel_file = request.FILES.get('excel_file')
                if excel_file:
                    file_name = excel_file.name.lower()

                    if file_name.endswith('.csv'):
                        decoded_file = excel_file.read().decode('utf-8').splitlines()
                        reader = csv.reader(decoded_file)
                        for row in reader:
                            if row and row[0].strip():
                                val = row[0].strip()
                                if val.lower() not in ['imei', 'serial', 'identifier', 'imei/serial']:
                                    identifiers_to_add.add(val)

                    elif file_name.endswith(('.xlsx', '.xls')):
                        wb = openpyxl.load_workbook(excel_file, data_only=True)
                        sheet = wb.active
                        for row in sheet.iter_rows(values_only=True):
                            if row and row[0]:
                                val = str(row[0]).strip()
                                if val.lower() not in ['imei', 'serial', 'identifier', 'imei/serial']:
                                    identifiers_to_add.add(val)
                    else:
                        messages.warning(request, "Unsupported file format. Please upload .xlsx, .xls, or .csv")

                # B. Manual input from the JS unit builder
                units_json = request.POST.get('units', '[]')
                try:
                    parsed_units = json.loads(units_json)
                    for u in parsed_units:
                        if u.get('identifier'):
                            identifiers_to_add.add(u['identifier'].strip())
                except Exception:
                    pass

                # C. Save the combined identifiers to the database
                for identifier in identifiers_to_add:
                    if not identifier:
                        continue

                    if product_type == 'Smartphone':
                        if Unit.objects.filter(identifier=identifier, unit_type='imei').exists():
                            continue
                        Unit.objects.create(
                            smartphone=product, identifier=identifier,
                            unit_type='imei', status='available', branch=branch
                        )
                    elif product_type == 'FeaturePhone':
                        if Unit.objects.filter(identifier=identifier, unit_type='imei').exists():
                            continue
                        Unit.objects.create(
                            featurephone=product, identifier=identifier,
                            unit_type='imei', status='available', branch=branch
                        )
                    else:  # Electronic
                        if Unit.objects.filter(identifier=identifier, unit_type='serial').exists():
                            continue
                        Unit.objects.create(
                            electronic=product, identifier=identifier,
                            unit_type='serial', status='available', branch=branch
                        )

                    added_count += 1

            # 4. Handle Accessories
            elif product_type == 'Accessory':
                try:
                    qty = int(float(request.POST.get('quantity', 0)))
                except Exception:
                    qty = 0

                if qty > 0:
                    added_count = qty

            # 5. Save the stock
            if added_count > 0:
                # Unique reference per restock → prevents UNIQUE constraint
                # failures on epa_stock_movements when the same product is
                # restocked more than once.
                restock_ref = (
                    f"RESTOCK-{timezone.now().strftime('%Y%m%d%H%M%S')}"
                    f"-{request.user.id}-{uuid.uuid4().hex[:6]}"
                )

                receive_stock(
                    product, branch, added_count, request.user,
                    reference_id=restock_ref,
                    notes="Restocked via Restock Page",
                )
                messages.success(
                    request,
                    f'✅ Successfully added {added_count} unit(s) to '
                    f'{product.name} at {branch.name}.'
                )
            else:
                messages.warning(
                    request,
                    'No valid quantity or units provided. Please paste IMEIs or upload a valid file.'
                )

            product.save()
            return redirect('epa_shop:epa-stock-restock-scanner')

        except Exception as e:
            messages.error(request, f'Error restocking product: {str(e)}')
            import traceback
            traceback.print_exc()

    branches = Branch.objects.filter(company=company, is_active=True)

    context = {
        'product': product,
        'product_type': product_type,
        'existing_units': existing_units,
        'branches': branches,
        'page_title': f'Restock - {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
    }
    return render(request, 'epa_shop/product_restock.html', context)


# ============================================
# PRODUCT UNIT
# ============================================

@login_required
def product_units(request, product_code):
    """View all units (IMEI/Serial) for a product with days since update"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    product, product_type = get_product_by_code(company, product_code)
    
    if not product:
        messages.error(request, f'Product with code "{product_code}" not found.')
        return redirect('/epa_shop/products/')
    
    if not is_viewing_company:
        if is_agent(request.user):
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if not owner or product.owner != owner:
                messages.error(request, 'You do not have permission to view units for this product.')
                return redirect('/epa_shop/products/')
        elif not is_admin_or_manager(request.user):
            user_branch = get_user_branch(request.user)
            if user_branch:
                # Option B: Check if this product exists in the user's branch
                if not product.branch_stocks.filter(branch=user_branch).exists():
                    messages.error(request, 'You do not have permission to view units from other branches.')
                    return redirect('/epa_shop/products/')
    
    units = []
    unit_count = 0
    available_count = 0
    sold_count = 0
    reserved_count = 0
    repair_count = 0
    
    if product_type == 'Smartphone':
        units = Unit.objects.filter(smartphone=product).select_related('branch').order_by('-created_at')

        if is_agent(request.user) and not is_viewing_company:
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner).exclude(status='sold')
            else:
                units = units.none()

        unit_count = units.count()

        for unit in units:
            sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
            unit.sale = sale_item.sale if sale_item else None

            if unit.updated_at:
                delta = timezone.now() - unit.updated_at
                unit.days_since_update = delta.days
            else:
                unit.days_since_update = 0

        available_count = units.filter(status='available').count()
        sold_count = units.filter(status='sold').count()
        reserved_count = units.filter(status='reserved').count()
        repair_count = units.filter(status='repair').count()

    elif product_type == 'FeaturePhone':
        units = Unit.objects.filter(featurephone=product).select_related('branch').order_by('-created_at')

        if is_agent(request.user) and not is_viewing_company:
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner).exclude(status='sold')
            else:
                units = units.none()

        unit_count = units.count()

        for unit in units:
            sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
            unit.sale = sale_item.sale if sale_item else None

            if unit.updated_at:
                delta = timezone.now() - unit.updated_at
                unit.days_since_update = delta.days
            else:
                unit.days_since_update = 0

        available_count = units.filter(status='available').count()
        sold_count = units.filter(status='sold').count()
        reserved_count = units.filter(status='reserved').count()
        repair_count = units.filter(status='repair').count()
        
    elif product_type == 'Electronic':
        # 👇 CHANGED: select_related('branch') instead of 'electronic__branch'
        units = Unit.objects.filter(electronic=product).select_related('branch').order_by('-created_at')
        
        if is_agent(request.user) and not is_viewing_company:
            owner = Owner.objects.filter(company=company, phone=request.user.phone).first()
            if owner:
                units = units.filter(owner=owner).exclude(status='sold')
            else:
                units = units.none()
        
        unit_count = units.count()
        
        for unit in units:
            sale_item = SaleItem.objects.filter(unit=unit).select_related('sale').first()
            unit.sale = sale_item.sale if sale_item else None
            
            if unit.updated_at:
                delta = timezone.now() - unit.updated_at
                unit.days_since_update = delta.days
            else:
                unit.days_since_update = 0
            
        available_count = units.filter(status='available').count()
        sold_count = units.filter(status='sold').count()
        reserved_count = units.filter(status='reserved').count()
        repair_count = units.filter(status='repair').count()
        
    elif product_type == 'Accessory':
        messages.info(request, 'Accessories do not have individual units.')
        return redirect(f'/epa_shop/products/{product_code}/')
    
    context = {
        'product': product,
        'product_type': product_type,
        'units': units,
        'unit_count': unit_count,
        'available_count': available_count,
        'sold_count': sold_count,
        'reserved_count': reserved_count,
        'repair_count': repair_count,
        'product_code': product.product_code,
        'is_agent': is_agent(request.user) and not is_viewing_company,
        'page_title': f'Units - {product.name}',
        'page_subtitle': f'Code: {product.product_code}',
    }
    return render(request, 'epa_shop/product_units.html', context)

# ============================================
# ACCESSORY LIST
# ============================================

@login_required
def accessory_list(request):
    """List only accessories with pagination"""
    company, is_viewing_company = get_active_company(request)
    
    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')
    
    accessories = Accessory.objects.filter(company=company, is_active=True)
    
    if not is_viewing_company:
        accessories = filter_by_user_access(accessories, request.user, 'product')
    
    accessories = accessories.order_by('-created_at')
    
    search_query = request.GET.get('search', '')
    if search_query:
        search_lower = search_query.lower()
        accessories = accessories.filter(
            Q(name__icontains=search_lower) |
            Q(brand__icontains=search_lower) |
            Q(model__icontains=search_lower) |
            Q(product_code__icontains=search_lower) |
            Q(accessory_type__icontains=search_lower)
        )
    
    category_filter = request.GET.get('category', '')
    if category_filter:
        accessories = accessories.filter(accessory_type=category_filter)
    
    accessory_types = Accessory.objects.filter(company=company, is_active=True).values_list('accessory_type', flat=True).distinct()
    accessory_types = [{'value': t, 'label': t.replace('_', ' ').title()} for t in accessory_types]
    
    per_page = int(request.GET.get('per_page', 20))
    paginator = Paginator(accessories, per_page)
    page = request.GET.get('page', 1)
    
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)
    
    context = {
        'accessories': page_obj.object_list,
        'page_obj': page_obj,
        'total_count': accessories.count(),
        'search_query': search_query,
        'category_filter': category_filter,
        'per_page': per_page,
        'accessory_types': accessory_types,
        'page_title': 'Accessories',
        'page_subtitle': 'Manage your accessories',
    }
    return render(request, 'epa_shop/accessory_list.html', context)


# ============================================
# BARCODE / LABEL VIEWS
# ============================================

@login_required
def barcode_png(request, kind, pk):
    """
    Return a Code128 barcode PNG for the product's product_code.
    Used as: <img src="/epa_shop/barcode/accessory/5.png">
    """
    company, _ = get_active_company(request)
    if not company:
        raise Http404("No active company")

    model = PRODUCT_KIND_MODELS.get(kind)
    if not model:
        raise Http404(f"Unknown product kind: {kind}")

    product = get_object_or_404(model, pk=pk, company=company)

    if not product.product_code:
        raise Http404("Product has no product_code")

    buffer = generate_barcode_image(product.product_code)
    return FileResponse(
        buffer,
        content_type='image/png',
        filename=f"{product.product_code}.png",
    )


@login_required
def label_single_pdf(request, kind, pk, size='medium'):
    """Single-label PDF (one page, one label) for roll printers."""
    company, _ = get_active_company(request)
    if not company:
        raise Http404("No active company")

    model = PRODUCT_KIND_MODELS.get(kind)
    if not model:
        raise Http404(f"Unknown product kind: {kind}")

    product = get_object_or_404(model, pk=pk, company=company)

    pdf = build_label_pdf([product], size=size)
    return FileResponse(
        pdf,
        content_type='application/pdf',
        filename=f"label-{product.product_code}.pdf",
    )


@login_required
def labels_mixed_pdf(request):
    """
    Bulk labels across mixed product kinds in a SINGLE PDF,
    with per-product quantities.

    URL: /epa_shop/labels-mixed.pdf?items=phone:1:10,accessory:5:3,electronic:3:1
         &size=medium&sheet=0

    Each item is "kind:pk:qty" (qty optional, defaults to 1).
    """
    company, _ = get_active_company(request)
    if not company:
        raise Http404("No active company")

    items_param = request.GET.get('items', '').strip()
    if not items_param:
        raise Http404("No items supplied")

    products = []  # expanded list — same product repeated qty times

    for chunk in items_param.split(','):
        chunk = chunk.strip()
        if not chunk:
            continue

        parts = chunk.split(':')
        if len(parts) < 2:
            continue

        kind = parts[0].strip()
        pk_str = parts[1].strip()
        qty_str = parts[2].strip() if len(parts) >= 3 else '1'

        if not pk_str.isdigit():
            continue
        pk = int(pk_str)

        try:
            qty = int(qty_str)
        except (ValueError, TypeError):
            qty = 1

        # Sanity cap so someone can't request 1 million pages
        qty = max(1, min(qty, 500))

        model = PRODUCT_KIND_MODELS.get(kind)
        if not model:
            continue

        product = model.objects.filter(pk=pk, company=company).first()
        if not product:
            continue

        # Repeat this product qty times in the label list
        for _ in range(qty):
            products.append(product)

    if not products:
        raise Http404("No matching products")

    size = request.GET.get('size', 'medium')
    use_sheet = request.GET.get('sheet', '0') == '1'

    if use_sheet:
        pdf = build_label_sheet_pdf(products, size=size)
        filename = "labels-mixed-sheet.pdf"
    else:
        pdf = build_label_pdf(products, size=size)
        filename = "labels-mixed.pdf"

    return FileResponse(pdf, content_type='application/pdf', filename=filename)


@login_required
def labels_bulk_pdf(request, kind):
    """
    Bulk label PDF.
    Query params: ids=1,2,3   size=medium   sheet=1
    """
    company, _ = get_active_company(request)
    if not company:
        raise Http404("No active company")

    model = PRODUCT_KIND_MODELS.get(kind)
    if not model:
        raise Http404(f"Unknown product kind: {kind}")

    ids_param = request.GET.get('ids', '')
    ids = [int(i) for i in ids_param.split(',') if i.strip().isdigit()]
    if not ids:
        raise Http404("No product ids supplied")

    products = list(model.objects.filter(pk__in=ids, company=company))

    size = request.GET.get('size', 'medium')
    use_sheet = request.GET.get('sheet', '0') == '1'

    if use_sheet:
        pdf = build_label_sheet_pdf(products, size=size)
        filename = f"labels-{kind}-sheet.pdf"
    else:
        pdf = build_label_pdf(products, size=size)
        filename = f"labels-{kind}.pdf"

    return FileResponse(pdf, content_type='application/pdf', filename=filename)


@login_required
def labels_print_page(request):
    """
    Dedicated page for managing and printing barcode labels.
    Restricted to company_admin, super_admin, stock_controller.
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # Role gate
    allowed_roles = ('company_admin', 'super_admin', 'stock_controller')
    if not is_viewing_company and request.user.role not in allowed_roles:
        messages.error(request, 'You do not have permission to print labels.')
        return redirect('/epa_shop/products/')

    # Build product list (same shape as product_list, minimal fields)
    all_products = []

    electronics = Electronic.objects.filter(company=company, is_active=True)
    for item in electronics:
        all_products.append({
            'pk': item.id,
            'kind': 'electronic',
            'product_code': item.product_code or '-',
            'name': item.display_name,
            'type': 'Electronic',
            'brand': item.brand or '-',
            'model': item.model_number or '-',
        })

    smartphones = Smartphone.objects.filter(company=company, is_active=True)
    for item in smartphones:
        all_products.append({
            'pk': item.id,
            'kind': 'smartphone',
            'product_code': item.product_code or '-',
            'name': item.display_name,
            'type': 'Smartphone',
            'brand': item.brand or '-',
            'model': item.model or '-',
        })

    featurephones = FeaturePhone.objects.filter(company=company, is_active=True)
    for item in featurephones:
        all_products.append({
            'pk': item.id,
            'kind': 'featurephone',
            'product_code': item.product_code or '-',
            'name': item.display_name,
            'type': 'Feature Phone',
            'brand': item.brand or '-',
            'model': item.model or '-',
        })

    accessories = Accessory.objects.filter(company=company, is_active=True)
    for item in accessories:
        all_products.append({
            'pk': item.id,
            'kind': 'accessory',
            'product_code': item.product_code or '-',
            'name': item.display_name,
            'type': 'Accessory',
            'brand': item.brand or '-',
            'model': item.model or '-',
        })

    all_products.sort(key=lambda x: x['product_code'])

    context = {
        'all_products_json': all_products,
        'total_count': len(all_products),
        'page_title': 'Print Labels',
        'page_subtitle': 'Select products and print barcode labels',
    }
    return render(request, 'epa_shop/labels_print.html', context)