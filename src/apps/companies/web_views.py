# apps/companies/web_views.py

import json
import logging
import re
import socket
import uuid
from datetime import timedelta
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from apps.settings.models import SystemSetting
from apps.companies.models import Branch
from apps.accounts.models import Membership
from apps.plans.models import Plan, Subscription
from .models import Company, BusinessType, CompanyJoinRequest, CompanyApplication
from .kcb_client import KCBClient
import cloudinary
import cloudinary.uploader
from django.conf import settings as django_settings
from apps.companies.support_utils import get_active_company
from django.core.paginator import Paginator


logger = logging.getLogger(__name__)
User = get_user_model()


# ============================================
# RECEIPT UPLOAD HELPER
# ============================================

def _receipt_cloudinary_config():
    """Point the Cloudinary SDK at the credentials from Django settings."""
    cfg = getattr(django_settings, 'CLOUDINARY_STORAGE', {})
    cloudinary.config(
        cloud_name=cfg.get('CLOUD_NAME', ''),
        api_key=cfg.get('API_KEY', ''),
        api_secret=cfg.get('API_SECRET', ''),
        secure=True,
    )


def _upload_receipt(file_obj, company_id, subscription_id):
    """
    Upload a payment receipt to Cloudinary and return its public_id.

    Layout: payment_receipts/<company_id>/<subscription_id>_<timestamp>

    - Images → resource_type='image'
    - PDFs   → resource_type='raw'
    """
    import time as _time

    _receipt_cloudinary_config()

    public_id = (
        f"payment_receipts/{company_id}/"
        f"{subscription_id}_{int(_time.time())}"
    )

    name = (file_obj.name or '').lower()
    resource_type = 'raw' if name.endswith('.pdf') else 'image'

    result = cloudinary.uploader.upload(
        file_obj,
        public_id=public_id,
        overwrite=False,
        resource_type=resource_type,
    )
    return result.get('public_id') or public_id


# ============================================
# CONSTANTS
# ============================================

SUPPORT_SESSION_KEYS = (
    'support_mode',
    'viewing_company_id',
    'support_started_at',
    'original_user_id',
)

ASSIGNABLE_ROLES = [
    ('company_staff',    'Company Staff'),
    ('company_cashier',  'Company Cashier'),
    ('company_agent',    'Company Agent'),
    ('company_manager',  'Company Manager'),
    ('stock_controller', 'Stock Controller'),
    ('mpesa_agent',      'M-Pesa Agent'),
]

# ============================================
# RECEIPT UPLOAD LIMITS
# ============================================
RECEIPT_ALLOWED_EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.pdf')
RECEIPT_MAX_SIZE = 5 * 1024 * 1024  # 5 MB

# Domain regex: matches "example.com", "sub.example.co.ke", etc.
DOMAIN_RE = re.compile(
    r'^[a-z0-9]'
    r'([a-z0-9\-]{0,61}[a-z0-9])?'
    r'(\.[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?)+$'
)


# ============================================
# HELPERS — DATES / PLANS / DOMAINS
# ============================================

def _parse_dt(value):
    """Parse a datetime-local string (e.g. '2026-09-11T14:30') into aware datetime."""
    if not value:
        return None
    dt = parse_datetime(value)
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _resolve_plan(plan_id):
    """Return the Plan object or None."""
    if not plan_id:
        return None
    return Plan.objects.filter(pk=plan_id).first()


def _compute_end_date(plan, start_dt=None):
    """
    Return the end_date for a plan based on its billing_cycle:
        monthly  → start + 30 days
        yearly   → start + 365 days
        lifetime → None
    """
    if not plan:
        return None
    start_dt = start_dt or timezone.now()
    if plan.billing_cycle == 'monthly':
        return start_dt + timedelta(days=30)
    if plan.billing_cycle == 'yearly':
        return start_dt + timedelta(days=365)
    return None  # lifetime


def _normalize_domain(raw):
    """
    Normalize a user-submitted domain:
      - lowercase
      - strip protocol (http:// / https://)
      - strip trailing slashes
      - strip leading 'www.'
    """
    if not raw:
        return ''
    d = raw.strip().lower()
    d = d.replace('https://', '').replace('http://', '')
    d = d.rstrip('/')
    if d.startswith('www.'):
        d = d[4:]
    return d


def _validate_domain(domain, exclude_company_id=None):
    """Return (is_valid, error_message). Empty domain is valid (means: none set)."""
    if not domain:
        return True, None

    if not DOMAIN_RE.match(domain):
        return False, f'Invalid domain format: "{domain}".'

    qs = Company.objects.filter(custom_domain__iexact=domain)
    if exclude_company_id:
        qs = qs.exclude(pk=exclude_company_id)
    if qs.exists():
        return False, f'Domain "{domain}" is already used by another company.'

    return True, None


def _sync_company_from_subscription(company, plan, start_dt, end_dt, status,
                                    renew=False, payment_method='', payment_reference=''):
    """
    Sync Company.plan + dates with a Subscription row.

    renew=False → edit the current row in place (fixing mistakes)
    renew=True  → expire the current row and create a NEW row (real renewal)
    """
    company.plan = plan
    company.subscription_start = start_dt
    company.subscription_end = end_dt
    company.save(update_fields=['plan', 'subscription_start', 'subscription_end'])

    if not plan:
        return None

    # ---------- RENEWAL: always create a new row ----------
    if renew:
        company.subscriptions.filter(status='active').update(status='expired')
        return Subscription.objects.create(
            company=company,
            plan=plan,
            start_date=start_dt or timezone.now(),
            end_date=end_dt,
            status=status or 'active',
            payment_method=payment_method,
            payment_reference=payment_reference,
        )

    # ---------- CORRECTION: edit the existing row ----------
    target = (
        company.subscriptions.filter(status='active').order_by('-created_at').first()
        or company.subscriptions.order_by('-created_at').first()
    )

    if target:
        target.plan = plan
        target.start_date = start_dt or target.start_date
        target.end_date = end_dt
        if status:
            target.status = status
        target.save()
        return target

    return Subscription.objects.create(
        company=company,
        plan=plan,
        start_date=start_dt or timezone.now(),
        end_date=end_dt,
        status=status or 'active',
    )


def _subscription_is_valid(sub):
    """True if the subscription row currently grants access."""
    if not sub:
        return False
    if sub.status != 'active':
        return False
    if sub.end_date and timezone.now() > sub.end_date:
        return False
    return True


def _clear_support_session(request):
    """Completely clear all support-mode session data."""
    for key in SUPPORT_SESSION_KEYS:
        request.session.pop(key, None)

    request.session.modified = True
    request.session.save()
    request.session.cycle_key()


def _is_super_admin(user):
    """True if the user is a Django superuser OR has the custom super_admin role."""
    return bool(
        user.is_authenticated
        and (user.is_superuser or getattr(user, 'role', None) == 'super_admin')
    )


def _can_manage_company(user, company):
    """True if the user can manage the given company's join requests."""
    if not user.is_authenticated:
        return False
    if _is_super_admin(user):
        return True
    return (
        getattr(user, 'role', None) == 'company_admin'
        and getattr(user, 'company_id', None) == company.id
    )


# ============================================
# COMPANY APPLICATIONS — PUBLIC VIEWS
# ============================================

def apply_company(request):
    """
    Public multi-step form for a new company to apply.
    Saves to CompanyApplication with status='pending'.
    """
    if request.method == 'POST':
        # Step 1: Company Info
        company_name = (request.POST.get('company_name') or '').strip()
        company_pin = (request.POST.get('company_pin') or '').strip()
        company_email = (request.POST.get('company_email') or '').strip()
        company_phone = (request.POST.get('company_phone') or '').strip()
        company_website = (request.POST.get('company_website') or '').strip()

        # Step 2: Address
        address = (request.POST.get('address') or '').strip()
        city = (request.POST.get('city') or '').strip()
        state = (request.POST.get('state') or '').strip()
        country = (request.POST.get('country') or '').strip()
        postal_code = (request.POST.get('postal_code') or '').strip()

        # Step 3: Admin User
        admin_first_name = (request.POST.get('admin_first_name') or '').strip()
        admin_last_name = (request.POST.get('admin_last_name') or '').strip()
        admin_email = (request.POST.get('admin_email') or '').strip().lower()
        admin_phone = (request.POST.get('admin_phone') or '').strip()
        admin_id_number = (request.POST.get('admin_id_number') or '').strip()

        # Step 4: Authentication
        password = request.POST.get('password') or ''
        pw_confirm = request.POST.get('password_confirm') or ''

        errors = []

        # Basic validation
        if not company_name:
            errors.append("Company name is required.")
        if not company_email:
            errors.append("Company email is required.")
        if not admin_first_name:
            errors.append("Admin first name is required.")
        if not admin_email:
            errors.append("Admin email is required.")
        if not password or len(password) < 8:
            errors.append("Password must be at least 8 characters.")
        if password != pw_confirm:
            errors.append("Passwords do not match.")

        # Check if email already exists in User or Application
        if User.objects.filter(email__iexact=admin_email).exists():
            errors.append("An account with this email already exists.")
        if CompanyApplication.objects.filter(admin_email__iexact=admin_email, status='pending').exists():
            errors.append("An application with this email is already pending review.")

        if errors:
            for e in errors:
                # Add 'modal-error' so base.html triggers the red popup
                messages.error(request, e, extra_tags='modal-error')
            return render(request, 'account/apply_company.html', {'post_data': request.POST})

        try:
            CompanyApplication.objects.create(
                company_name=company_name,
                company_pin=company_pin,
                company_email=company_email,
                company_phone=company_phone,
                company_website=company_website,
                address=address,
                city=city,
                state=state,
                country=country,
                postal_code=postal_code,
                admin_first_name=admin_first_name,
                admin_last_name=admin_last_name,
                admin_email=admin_email,
                admin_phone=admin_phone,
                admin_id_number=admin_id_number,
                password_hash=make_password(password),
                status='pending'
            )
            
            # Add 'modal-success' so base.html triggers the green popup
            messages.success(
                request, 
                "Application submitted successfully! Our team will review it and contact you shortly.", 
                extra_tags='modal-success'
            )
            return redirect('/accounts/login/')
            
        except Exception as e:
            logger.exception("Company application failed")
            # Add 'modal-error' so base.html triggers the red popup
            messages.error(request, f"An error occurred: {e}", extra_tags='modal-error')
            return render(request, 'account/apply_company.html', {'post_data': request.POST})

    return render(request, 'account/apply_company.html')


# ============================================
# COMPANY APPLICATIONS — SUPER ADMIN APPROVAL
# ============================================

@login_required
@staff_member_required
def company_application_list(request):
    """List pending company applications for super admin review."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        messages.error(request, "Access denied.")
        return redirect('/dashboard/')

    applications = CompanyApplication.objects.filter(
        status='pending'
    ).order_by('-created_at')

    context = {
        'applications': applications,
        'pending_count': applications.count(),
        'approved_count': CompanyApplication.objects.filter(status='approved').count(),
        'rejected_count': CompanyApplication.objects.filter(status='rejected').count(),
        'page_title': 'Company Applications',
        'page_subtitle': 'Pending reviews',
    }
    return render(request, 'superadmin/company_applications.html', context)


@login_required
@staff_member_required
def approve_company_application(request, app_id):
    """Approve a pending company application → create Company + User + Subscription."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        messages.error(request, "Access denied.")
        return redirect('/dashboard/')

    application = get_object_or_404(CompanyApplication, id=app_id)

    if application.status != 'pending':
        messages.warning(request, "This application has already been reviewed.")
        return redirect('companies:company-application-list')

    business_types = BusinessType.objects.filter(is_active=True).order_by('name')
    plans = Plan.objects.filter(is_active=True).order_by('order', 'price')

    if request.method == 'POST':
        plan_id = request.POST.get('plan')
        business_type_id = request.POST.get('business_type')
        plan = _resolve_plan(plan_id)

        if not plan:
            messages.error(request, "Please select a valid plan.")
            return redirect('companies:approve-company-application', app_id=app_id)

        # Collect form data (fall back to application data if missing)
        name = request.POST.get('name') or application.company_name
        email = request.POST.get('email') or application.company_email
        phone = request.POST.get('phone') or application.company_phone

        try:
            with transaction.atomic():
                # 1. Create Company
                company = Company.objects.create(
                    name=name,
                    business_type_id=business_type_id or None,
                    registration_number=request.POST.get('registration_number', application.company_pin),
                    address=request.POST.get('address', application.address),
                    city=request.POST.get('city', application.city),
                    state=request.POST.get('state', application.state),
                    country=request.POST.get('country', application.country),
                    postal_code=request.POST.get('postal_code', application.postal_code),
                    email=email,
                    phone=phone,
                    website=request.POST.get('website', application.company_website),
                    custom_domain=request.POST.get('custom_domain', '') or None,
                    domain_verified=request.POST.get('domain_verified') == 'on',
                    plan=plan,
                    status='active',
                    is_active=True,
                    created_by=request.user,
                )

                # 2. Create Company Admin User
                admin_user = User.objects.create(
                    username=application.admin_email,
                    email=application.admin_email,
                    first_name=application.admin_first_name,
                    last_name=application.admin_last_name,
                    phone=application.admin_phone,
                    role='company_admin',
                    company=company,
                    password=application.password_hash,
                    is_verified=True,
                    is_active=True,
                )

                # 2b. Create Membership - BILA HII ADMIN HAWEZI LOGIN
                # Login inasoma user.memberships, sio user.company
                Membership.objects.get_or_create(
                    user=admin_user,
                    company=company,
                    defaults={'role': 'company_admin', 'is_active': True},
                )

                # 3. Create Subscription
                start_dt = _parse_dt(request.POST.get('subscription_start')) or timezone.now()
                end_dt = _parse_dt(request.POST.get('subscription_end'))
                
                if not end_dt:
                    end_dt = _compute_end_date(plan, start_dt)

                Subscription.objects.create(
                    company=company,
                    plan=plan,
                    start_date=start_dt,
                    end_date=end_dt,
                    status=request.POST.get('subscription_status', 'active'),
                )

                # 4. Update Application Status
                application.status = 'approved'
                application.save(update_fields=['status'])

            messages.success(
                request,
                f"Company '{company.name}' approved! Admin user '{application.admin_email}' created."
            )
            return redirect('companies:company-application-list')

        except Exception as e:
            logger.exception("Failed to approve company application")
            messages.error(request, f"Error: {e}")

    context = {
        'application': application,
        'business_types': business_types,
        'plans': plans,
        'page_title': 'Approve Application',
        'page_subtitle': application.company_name,
    }
    return render(request, 'superadmin/approve_application.html', context)

@login_required
@staff_member_required
def reject_company_application(request, app_id):
    """Reject a pending company application."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        messages.error(request, "Access denied.")
        return redirect('/dashboard/')

    application = get_object_or_404(CompanyApplication, id=app_id)

    if request.method == 'POST':
        (request.POST.get('reason') or '').strip()
        application.status = 'rejected'
        application.save(update_fields=['status'])
        messages.success(request, f"Application from '{application.company_name}' rejected.")
        return redirect('companies:company-application-list')

    context = {
        'application': application,
        'page_title': 'Reject Application',
        'page_subtitle': application.company_name,
    }
    return render(request, 'superadmin/reject_application.html', context)


# ============================================
# JOIN REQUESTS — LIST
# ============================================

@login_required
def company_join_requests(request, company_id):
    """
    Pending / approved / rejected join requests for a company.

    Access:
      - super_admin      → any company
      - company_admin    → only their own company
    """
    company = get_object_or_404(
        Company.objects.select_related('business_type', 'plan'),
        pk=company_id,
    )

    if not _can_manage_company(request.user, company):
        messages.error(request, "You don't have access to this page.")
        return redirect('/no-access/')

    pending = (
        company.join_requests
        .filter(status='pending')
        .select_related('company')
        .order_by('-created_at')
    )
    approved = (
        company.join_requests
        .filter(status='approved')
        .select_related('reviewed_by', 'assigned_user', 'assigned_branch')
        .order_by('-reviewed_at')[:20]
    )
    rejected = (
        company.join_requests
        .filter(status='rejected')
        .select_related('reviewed_by')
        .order_by('-reviewed_at')[:20]
    )

    # Full counts (independent of the [:20] slice)
    approved_count = company.join_requests.filter(status='approved').count()
    rejected_count = company.join_requests.filter(status='rejected').count()

    branches = (
        Branch.objects
        .filter(company=company, is_active=True)
        .order_by('name')
    )

    context = {
        'company': company,
        'pending': pending,
        'approved': approved,
        'rejected': rejected,
        'pending_count': pending.count(),
        'approved_count': approved_count,
        'rejected_count': rejected_count,
        'branches': branches,
        'roles': ASSIGNABLE_ROLES,
        'page_title': 'Join Requests',
        'page_subtitle': f'{company.name} ({company.company_id})',
    }
    return render(request, 'companies/join_requests.html', context)


# ============================================
# JOIN REQUESTS — APPROVE
# ============================================

@login_required
@require_POST
def company_join_request_approve(request, company_id, request_id):
    """
    Approve a pending join request → create the User account.

    Reads optional fields from the approve modal:
        role, branch_id, staff_id, department, position

    Also records the actual assignment on the join request
    (assigned_role, assigned_user, assigned_branch) so the
    Approved tab can display what was really given.
    """
    company = get_object_or_404(Company, pk=company_id)
    req = get_object_or_404(CompanyJoinRequest, pk=request_id, company=company)

    if not _can_manage_company(request.user, company):
        messages.error(request, "You don't have access to approve requests.")
        return redirect('/no-access/')

    if req.status != 'pending':
        messages.warning(request, 'This request has already been reviewed.')
        return redirect('companies:company-join-requests', company_id=company.id)

    # ---------- Uniqueness ----------
    if User.objects.filter(username__iexact=req.username).exists():
        messages.error(request, f'Cannot approve — username "{req.username}" is already taken.')
        return redirect('companies:company-join-requests', company_id=company.id)

    if User.objects.filter(email__iexact=req.email).exists():
        messages.error(request, f'Cannot approve — email "{req.email}" is already registered.')
        return redirect('companies:company-join-requests', company_id=company.id)

    # ---------- Values from the approve modal ----------
    requested_role = (request.POST.get('role') or '').strip()
    branch_id      = (request.POST.get('branch_id') or '').strip() or None
    staff_id       = (request.POST.get('staff_id') or '').strip()
    department     = (request.POST.get('department') or '').strip()
    position       = (request.POST.get('position') or '').strip()

    # Validate: only allow assignable roles
    allowed_roles = {value for value, _ in ASSIGNABLE_ROLES}
    if requested_role in allowed_roles:
        role = requested_role
    elif req.requested_role in allowed_roles:
        role = req.requested_role
    else:
        role = 'company_staff'

    # ---------- Create user + mark request atomically ----------
    try:
        with transaction.atomic():
            user = User.objects.create(
                username=req.username,
                email=req.email,
                first_name=req.first_name,
                last_name=req.last_name,
                phone=req.phone,
                role=role,
                company=company,
                branch_id=branch_id,
                staff_id=staff_id,
                department=department,
                position=position,
                password=req.password_hash,
                is_active=True,
                is_verified=True,
            )

            # Resolve the Branch instance (for the assignment record)
            branch_obj = None
            if branch_id:
                branch_obj = Branch.objects.filter(pk=branch_id, company=company).first()

            # Save the assignment on the join request
            req.mark_approved(
                reviewed_by=request.user,
                assigned_user=user,
                assigned_role=role,
                assigned_branch=branch_obj,
            )

        messages.success(
            request,
            f'Approved! {user.first_name or user.username} can now log in as '
            f'{user.get_role_display()}.'
        )
    except Exception as e:
        logger.exception("Failed to approve join request %s", req.id)
        messages.error(request, f'Error creating user: {e}')

    return redirect('companies:company-join-requests', company_id=company.id)


# ============================================
# JOIN REQUESTS — REJECT
# ============================================

@login_required
@require_POST
def company_join_request_reject(request, company_id, request_id):
    """Reject a pending join request and clean up any auto-created user."""
    company = get_object_or_404(Company, pk=company_id)
    req = get_object_or_404(CompanyJoinRequest, pk=request_id, company=company)

    if not _can_manage_company(request.user, company):
        messages.error(request, "You don't have access to reject requests.")
        return redirect('/no-access/')

    if req.status != 'pending':
        messages.warning(request, 'This request has already been reviewed.')
        return redirect('companies:company-join-requests', company_id=company.id)

    reason = (request.POST.get('reason') or '').strip()

    # ---------- Clean up an auto-created User, if any ----------
    stale_qs = User.objects.filter(
        email__iexact=req.email,
        company=company,
        is_active=True,
        is_verified=True,
    )
    deleted_count = stale_qs.count()
    if deleted_count:
        for u in stale_qs:
            logger.info(
                "Reject: deleting auto-created user id=%s username=%s "
                "email=%s role=%s (from join request %s)",
                u.pk, u.username, u.email, u.role, req.pk,
            )
        stale_qs.delete()

    req.mark_rejected(request.user, reason)

    msg = f'Request from {req.full_name} has been rejected.'
    if deleted_count:
        msg += f' {deleted_count} auto-created account(s) removed.'

    messages.success(request, msg)
    return redirect('companies:company-join-requests', company_id=company.id)


# ============================================
# JOIN REQUEST — RESET TO PENDING
# ============================================

@login_required
@require_POST
def company_join_request_reset(request, company_id, request_id):
    """
    Move an already-reviewed join request back to 'pending'.

    Cleanup behavior:
      - If the request was APPROVED and a User account was auto-created by
        the approval flow, that user is DELETED so the request can be
        re-approved cleanly without a username/email collision.
      - Manually-created users are NOT touched.
      - If the request was REJECTED, no user exists → nothing to clean up.
    """
    company = get_object_or_404(Company, pk=company_id)
    req = get_object_or_404(CompanyJoinRequest, pk=request_id, company=company)

    if not _can_manage_company(request.user, company):
        messages.error(request, "You don't have access to modify requests.")
        return redirect('/no-access/')

    if req.status == 'pending':
        messages.info(request, 'This request is already pending.')
        return redirect('companies:company-join-requests', company_id=company.id)

    old_status = req.status
    deleted_count = 0

    # ---------- Clean up an auto-created User, if any ----------
    if old_status == 'approved':
        stale_qs = User.objects.filter(
            email__iexact=req.email,
            company=company,
            is_active=True,
            is_verified=True,
        )
        deleted_count = stale_qs.count()
        if deleted_count:
            for u in stale_qs:
                logger.info(
                    "Reset: deleting auto-created user id=%s username=%s "
                    "email=%s role=%s (from join request %s)",
                    u.pk, u.username, u.email, u.role, req.pk,
                )
            stale_qs.delete()

    # mark_pending clears assigned_role / assigned_user / assigned_branch
    req.mark_pending()

    msg = (
        f'Request from {req.full_name} has been moved back to Pending '
        f'(was {old_status}).'
    )
    if deleted_count:
        msg += f' {deleted_count} auto-created account(s) removed.'

    messages.success(request, msg)
    return redirect('companies:company-join-requests', company_id=company.id)


# ============================================
# SUBSCRIPTION EXPIRED LANDING PAGE
# ============================================

@login_required
def subscription_expired(request):
    """Landing page for users whose company subscription has expired."""
    company = getattr(request.user, 'company', None)
    sub = company.latest_subscription if company else None

    context = {
        'company': company,
        'subscription': sub,
        'days_since_expiry': (
            (timezone.now() - sub.end_date).days
            if sub and sub.end_date else None
        ),
        'page_title': 'Subscription Expired',
        'page_subtitle': 'Your subscription has ended',
    }
    return render(request, 'companies/subscription_expired.html', context)


# ============================================
# COMPANY LIST
# ============================================

@login_required
@staff_member_required
def company_list(request):
    """List all companies with plan details."""
    companies = (
        Company.objects
        .select_related('plan', 'business_type')
        .prefetch_related('subscriptions__plan')
        .order_by('-created_at')
    )

    context = {
        'companies': companies,
        'total_companies': companies.count(),
        'active_companies': companies.filter(is_active=True).count(),
        'inactive_companies': companies.filter(is_active=False).count(),
        'expired_companies': companies.filter(
            subscriptions__status='expired'
        ).distinct().count(),
        'page_title': 'Companies',
        'page_subtitle': 'Manage all companies',
    }
    return render(request, 'companies/list.html', context)


# ============================================
# COMPANY CREATE / EDIT - SHARED FORM
# ============================================

@login_required
@staff_member_required
def company_create(request):
    """Create a new company + initial subscription."""
    return _company_form(request, company=None)

@login_required
@staff_member_required
def company_edit(request, pk):
    """Edit a company + its subscription."""
    company = get_object_or_404(Company, pk=pk)
    return _company_form(request, company=company)

def _company_form(request, company=None):
    """Shared create/edit logic. One template: companies/form.html"""
    is_edit = company is not None
    business_types = BusinessType.objects.filter(is_active=True).order_by('name')
    plans = Plan.objects.filter(is_active=True).order_by('order', 'price')

    if request.method == 'POST':
        return _company_form_save(request, company, business_types, plans)

    # GET: jaza form_data kutoka kwenye company (edit) au tupu (create)
    form_data = {}
    if is_edit:
        latest = company.latest_subscription
        form_data = {
            'name': company.name,
            'display_name': company.display_name or '',
            'subdomain': company.subdomain or '',
            'business_type': str(company.business_type_id or ''),
            'registration_number': company.registration_number or '',
            'email': company.email or '',
            'phone': company.phone or '',
            'website': company.website or '',
            'address': company.address or '',
            'city': company.city or '',
            'state': company.state or '',
            'country': company.country or '',
            'postal_code': company.postal_code or '',
            'custom_domain': company.custom_domain or '',
            'domain_verified': company.domain_verified,
            'plan': str(company.plan_id or latest.plan_id if latest else ''),
            'subscription_start': _dt_to_input(company.subscription_start),
            'subscription_end': _dt_to_input(company.subscription_end),
            'subscription_status': latest.status if latest else 'active',
            'is_active': company.is_active,
        }

    return render(request, 'companies/form.html', {
        'company': company,
        'is_edit': is_edit,
        'business_types': business_types,
        'plans': plans,
        'form_data': form_data,
        'page_title': f'Edit Company - {company.name}' if is_edit else 'Create Company',
        'page_subtitle': f'Editing {company.name}' if is_edit else 'Add a new company',
    })

def _company_form_save(request, company, business_types, plans):
    """POST handler kwa create + edit."""
    is_edit = company is not None
    post = request.POST

    name = (post.get('name') or '').strip()
    subdomain_raw = (post.get('subdomain') or '').strip().lower()
    business_type_id = post.get('business_type') or None
    plan_id = post.get('plan')
    is_active = post.get('is_active') == 'on' if is_edit else True

    start_raw = post.get('subscription_start')
    end_raw = post.get('subscription_end')
    sub_status = post.get('subscription_status', 'active')

    custom_domain = _normalize_domain(post.get('custom_domain', ''))
    domain_verified = post.get('domain_verified') == 'on'

    def _fail(msg):
        messages.error(request, msg)
        return render(request, 'companies/form.html', {
            'company': company,
            'is_edit': is_edit,
            'business_types': business_types,
            'plans': plans,
            'form_data': post,  # rudisha kile user aliandika, kisipotee
            'page_title': 'Edit Company' if is_edit else 'Create Company',
        })

    # ---------- Validation ----------
    if not name:
        return _fail('Company name is required.')

    # Subdomain: kama tupu, tengeneza kutoka kwenye name. Kama ipo, slugify + hakikisha unique
    from django.utils.text import slugify
    subdomain = slugify(subdomain_raw) if subdomain_raw else None
    if subdomain:
        qs = Company.objects.filter(subdomain__iexact=subdomain)
        if is_edit:
            qs = qs.exclude(pk=company.pk)
        if qs.exists():
            return _fail(f"Subdomain '{subdomain}' tayari inatumika. Chagua nyingine.")

    domain_ok, domain_err = _validate_domain(
        custom_domain,
        exclude_company_id=company.pk if is_edit else None,
    )
    if not domain_ok:
        return _fail(domain_err)

    try:
        plan = _resolve_plan(plan_id)
        start_dt = _parse_dt(start_raw) or (timezone.now() if not is_edit else None)
        end_dt = _parse_dt(end_raw)

        # ---------- Common fields ----------
        fields = {
            'name': name,
            'business_type_id': business_type_id,
            'registration_number': post.get('registration_number', ''),
            'address': post.get('address', ''),
            'city': post.get('city', ''),
            'state': post.get('state', ''),
            'country': post.get('country', ''),
            'postal_code': post.get('postal_code', ''),
            'email': post.get('email', ''),
            'phone': post.get('phone', ''),
            'website': post.get('website', ''),
        }

        if is_edit:
            # ---- EDIT ----
            for k, v in fields.items():
                setattr(company, k, v)

            # Subdomain: badilisha tu kama user ameandika mpya
            if subdomain:
                company.subdomain = subdomain
            # Kama subdomain ni tupu na company haina subdomain, tengeneza kutoka kwenye name
            if not company.subdomain:
                company.subdomain = generate_unique_subdomain(name, exclude_pk=company.pk)

            # Custom domain: kama imebadilika, lazima i-verify upya
            if custom_domain != (company.custom_domain or ''):
                company.custom_domain = custom_domain or None
                company.domain_verified = False
            else:
                company.domain_verified = domain_verified

            # Sync is_active <-> status
            if is_active:
                if company.status in ('inactive', ''):
                    company.status = 'active'
                company.is_active = True
            else:
                company.status = 'inactive'
                company.is_active = False

            _sync_company_from_subscription(
                company=company, plan=plan,
                start_dt=start_dt, end_dt=end_dt, status=sub_status,
            )

            latest = company.latest_subscription
            if is_active and not _subscription_is_valid(latest):
                messages.warning(
                    request,
                    'Company set to Active, but the subscription is not currently '
                    'valid. Adjust the subscription dates or status to fully restore access.'
                )

            company.save()
            messages.success(request, f'Company "{name}" updated successfully!')

        else:
            # ---- CREATE ----
            company = Company.objects.create(
                **fields,
                subdomain=subdomain,  # None -> model ita-auto-generate kutoka kwenye name
                custom_domain=custom_domain or None,
                domain_verified=domain_verified,
                plan=plan,
                subscription_start=start_dt,
                subscription_end=end_dt,
                created_by=request.user,
                is_active=True,
                status='active',
            )
            if plan:
                Subscription.objects.create(
                    company=company, plan=plan,
                    start_date=start_dt, end_date=end_dt, status=sub_status,
                )
            messages.success(request, f'Company "{name}" created successfully!')

        return redirect('companies:company-detail', pk=company.pk)

    except Exception as e:
        return _fail(f'Error {"updating" if is_edit else "creating"} company: {e}')

def _dt_to_input(dt):
    """datetime -> 'YYYY-MM-DDTHH:MM' kwa <input type=datetime-local>"""
    if not dt:
        return ''
    if timezone.is_aware(dt):
        dt = timezone.localtime(dt)
    return dt.strftime('%Y-%m-%dT%H:%M')


# ============================================
# COMPANY DETAIL
# ============================================

@login_required
@staff_member_required
def company_detail(request, pk):
    """View company details."""
    company = get_object_or_404(
        Company.objects.select_related('plan', 'business_type'),
        pk=pk,
    )

    employee_count = company.users.count()
    subscription = company.active_subscription
    limits = company.limits
    features = company.plan_features

    employee_usage_pct = 0
    if limits.get('employees'):
        employee_usage_pct = min(
            100,
            int((employee_count / limits['employees']) * 100),
        )

    context = {
        'company': company,
        'employee_count': employee_count,
        'plan': company.current_plan,
        'subscription': subscription,
        'limits': limits,
        'features': features,
        'employee_usage_pct': employee_usage_pct,
        'page_title': company.name,
        'page_subtitle': 'Company details',
    }
    return render(request, 'companies/detail.html', context)


# ============================================
# VERIFY CUSTOM DOMAIN (DNS CHECK)
# ============================================
@login_required
@staff_member_required
@require_POST
def company_verify_domain(request, pk):
    """
    Quick DNS check: does the company's custom_domain resolve?
    Accepts an optional 'domain' POST param to verify the *current*
    input value (not just the saved one).
    """
    company = get_object_or_404(Company, pk=pk)

    # Prefer the domain currently typed in the form (normalized), fall back to saved.
    raw = ''
    if request.content_type and request.content_type.startswith('application/json'):
        try:
            raw = (json.loads(request.body.decode() or '{}').get('domain') or '')
        except json.JSONDecodeError:
            raw = ''
    else:
        raw = request.POST.get('domain', '')

    domain = _normalize_domain(raw) or company.custom_domain

    if not domain:
        return JsonResponse({
            'success': False,
            'verified': False,
            'message': 'No custom domain set for this company.',
        }, status=400)

    # Try both apex and www. — DNS may only have one configured
    resolved_ip = None
    tried = []
    for candidate in dict.fromkeys([domain, f'www.{domain}']):
        tried.append(candidate)
        try:
            resolved_ip = socket.gethostbyname(candidate)
            domain = candidate  # remember which one worked
            break
        except socket.gaierror:
            continue

    if not resolved_ip:
        company.domain_verified = False
        company.save(update_fields=['domain_verified'])
        return JsonResponse({
            'success': False,
            'verified': False,
            'message': (
                f'{" / ".join(tried)} does not resolve. '
                f'Check the DNS A/AAAA records.'
            ),
        })

    company.custom_domain = domain
    company.domain_verified = True
    company.save(update_fields=['custom_domain', 'domain_verified'])

    return JsonResponse({
        'success': True,
        'verified': True,
        'resolved_ip': resolved_ip,
        'domain': domain,
        'message': f'{domain} resolves to {resolved_ip}. Marked as verified.',
    })

# ============================================
# COMPANY DELETE
# ============================================

@login_required
@staff_member_required
def company_delete(request, pk):
    """Delete a company."""
    company = get_object_or_404(Company, pk=pk)

    if request.method == 'POST':
        try:
            name = company.name
            company.delete()
            messages.success(request, f'Company "{name}" deleted successfully!')
            return redirect('companies:company-list')
        except Exception as e:
            messages.error(request, f'Error deleting company: {e}')

    context = {
        'company': company,
        'page_title': 'Delete Company',
        'page_subtitle': f'Confirm deletion of {company.name}',
    }
    return render(request, 'companies/delete.html', context)



# ============================================
# COMPANY PAYMENTS
# ============================================

@login_required
def company_payments(request, pk):
    """
    Renewal / payment page.
    Middleware MUST exempt this URL, otherwise users get stuck in a loop.
    """
    company = get_object_or_404(Company, pk=pk)

    if not _is_super_admin(request.user):
        if getattr(request.user, 'company_id', None) != company.id:
            messages.error(request, "You don't have access to this payment page.")
            return redirect('subscription-expired')

    plans = Plan.objects.filter(is_active=True, is_featured=True).order_by('order', 'price')

    # ---------- Settings helper: coerce booleans correctly ----------
    def s(key, default=''):
        try:
            val = SystemSetting.get_setting(key, default)
            return val
        except Exception:
            return default

    def s_bool(key, default=False):
        """
        Return a real Python bool from a SystemSetting that was saved as
        'true' / 'false' string. Handles:
          - True / False (already coerced by get_setting)
          - 'true' / '1' / 'yes' / 'on'
          - 'false' / '0' / 'no' / 'off' / '' / None
        """
        val = s(key, default)
        if isinstance(val, bool):
            return val
        if val is None:
            return bool(default)
        return str(val).strip().lower() in ('true', '1', 'yes', 'on')

    # ---------- Manual / offline payment methods ----------
    manual_methods = []

    # Buy Goods (Till)
    if s_bool('PAYMENT_BUY_GOODS_ENABLED', False):
        till = (s('PAYMENT_BUY_GOODS_TILL', '') or '').strip()
        name = (s('PAYMENT_BUY_GOODS_NAME', '') or '').strip()
        lines = []
        if till:
            lines.append(('Till Number', till))
        if name:
            lines.append(('Business Name', name))
        if lines:
            manual_methods.append({
                'id': 'buy_goods',
                'title': 'Buy Goods (Till)',
                'icon': 'fa-store',
                'lines': lines,
            })

    # Paybill
    if s_bool('PAYMENT_PAYBILL_ENABLED', False):
        number  = (s('PAYMENT_PAYBILL_NUMBER', '') or '').strip()
        account = (s('PAYMENT_PAYBILL_ACCOUNT', '') or '').strip()
        name    = (s('PAYMENT_PAYBILL_NAME', '') or '').strip()
        account = account.replace('{company_id}', str(company.id))
        lines = []
        if number:
            lines.append(('Paybill Number', number))
        if account:
            lines.append(('Account Number', account))
        if name:
            lines.append(('Business Name', name))
        if lines:
            manual_methods.append({
                'id': 'paybill',
                'title': 'Paybill',
                'icon': 'fa-file-invoice',
                'lines': lines,
            })

    # Send Money
    if s_bool('PAYMENT_SEND_MONEY_ENABLED', False):
        phone = (s('PAYMENT_SEND_MONEY_PHONE', '') or '').strip()
        name  = (s('PAYMENT_SEND_MONEY_NAME', '') or '').strip()
        lines = []
        if phone:
            lines.append(('Phone Number', phone))
        if name:
            lines.append(('Recipient', name))
        if lines:
            manual_methods.append({
                'id': 'send_money',
                'title': 'Send Money',
                'icon': 'fa-mobile-alt',
                'lines': lines,
            })

    # Bank Transfer
    if s_bool('PAYMENT_BANK_ENABLED', False):
        bank_name = (s('PAYMENT_BANK_NAME', '') or '').strip()
        acc_name  = (s('PAYMENT_BANK_ACCOUNT_NAME', '') or '').strip()
        acc_no    = (s('PAYMENT_BANK_ACCOUNT_NUMBER', '') or '').strip()
        branch    = (s('PAYMENT_BANK_BRANCH', '') or '').strip()
        swift     = (s('PAYMENT_BANK_SWIFT', '') or '').strip()
        lines = []
        if bank_name:
            lines.append(('Bank', bank_name))
        if acc_name:
            lines.append(('Account Name', acc_name))
        if acc_no:
            lines.append(('Account Number', acc_no))
        if branch:
            lines.append(('Branch', branch))
        if swift:
            lines.append(('SWIFT', swift))
        if lines:
            manual_methods.append({
                'id': 'bank',
                'title': 'Bank Transfer',
                'icon': 'fa-university',
                'lines': lines,
            })

    # ---------- STK Push: available if API enabled OR explicit STK toggle ----------
    api_enabled = s_bool('PAYMENT_MPESA_API_ENABLED', False)
    stk_toggle  = s_bool('PAYMENT_MPESA_STK_ENABLED', True)
    stk_enabled = api_enabled or stk_toggle

    # ---------- Hint for admins / customers when nothing is configured ----------
    hint_payment_methods = None
    if not stk_enabled and not manual_methods:
        hint_payment_methods = (
            'No payment methods configured. '
            'Enable "M-Pesa API Integration" (Settings → Payment), '
            'or turn on at least one manual method '
            '(Buy Goods, Paybill, Send Money, Bank Transfer).'
        )

    context = {
        'company': company,
        'plans': plans,
        'current_subscription': company.latest_subscription,
        'page_title': 'Renew Subscription',
        'page_subtitle': company.name,

        # Payment methods for the template
        'manual_methods':        manual_methods,
        'stk_enabled':           stk_enabled,
        'manual_instructions':   s('PAYMENT_MANUAL_INSTRUCTIONS', ''),
        'hint_payment_methods':  hint_payment_methods,
    }
    return render(request, 'companies/payments.html', context)


# ============================================
# MANUAL / OFFLINE PAYMENT — RECORD
# ============================================

@login_required
@require_POST
def company_payments_manual(request, pk):
    """
    Record a manual (offline) payment claim, with an optional receipt.
    Accepts multipart/form-data (file upload) OR JSON (no file).
    Creates a pending Subscription row for admin review.
    """
    try:
        company = get_object_or_404(Company, pk=pk)

        if not _is_super_admin(request.user):
            if getattr(request.user, 'company_id', None) != company.id:
                return JsonResponse(
                    {'success': False, 'error': 'Access denied.'}, status=403
                )

        # ---- Parse payload: form-data (with file) or JSON ----
        if request.content_type and request.content_type.startswith('multipart/'):
            plan_id       = request.POST.get('plan_id')
            reference     = (request.POST.get('reference') or '').strip()
            method        = (request.POST.get('method') or 'manual').strip()
            payment_msg   = (request.POST.get('payment_message') or '').strip()
            receipt_file  = request.FILES.get('receipt')
        else:
            try:
                payload = json.loads(request.body.decode() or '{}')
            except json.JSONDecodeError:
                return JsonResponse(
                    {'success': False, 'error': 'Invalid JSON.'}, status=400
                )
            plan_id       = payload.get('plan_id')
            reference     = (payload.get('reference') or '').strip()
            method        = (payload.get('method') or 'manual').strip()
            payment_msg   = (payload.get('payment_message') or '').strip()
            receipt_file  = None

        if not plan_id or not reference:
            return JsonResponse(
                {'success': False, 'error': 'Missing plan or reference.'}, status=400
            )

        plan = get_object_or_404(Plan, pk=plan_id)

        start_dt = timezone.now()
        end_dt   = _compute_end_date(plan, start_dt)

        # ---- Create the Subscription row FIRST (so we have an ID) ----
        sub = Subscription.objects.create(
            company=company,
            plan=plan,
            start_date=start_dt,
            end_date=end_dt,
            status='pending',
            payment_method=method or 'manual',
            payment_reference=reference,
            payment_message=payment_msg,
        )

        # ---- Upload receipt (if any) ----
        if receipt_file:
            if receipt_file.size > RECEIPT_MAX_SIZE:
                sub.delete()
                return JsonResponse(
                    {'success': False, 'error': 'Receipt too large (max 5 MB).'},
                    status=400,
                )
            fname = (receipt_file.name or '').lower()
            if not fname.endswith(RECEIPT_ALLOWED_EXTS):
                sub.delete()
                allowed = ', '.join(RECEIPT_ALLOWED_EXTS)
                return JsonResponse(
                    {'success': False, 'error': f'Invalid file type. Allowed: {allowed}'},
                    status=400,
                )
            try:
                sub.payment_receipt = _upload_receipt(
                    receipt_file, company.id, sub.id
                )
                sub.save(update_fields=['payment_receipt'])
            except Exception as exc:
                sub.delete()
                logger.exception("Receipt upload failed")
                return JsonResponse(
                    {'success': False, 'error': f'Upload failed: {exc}'},
                    status=500,
                )

        logger.info(
            "Manual payment recorded: company=%s sub=%s ref=%s receipt=%s",
            company.id, sub.id, reference, bool(sub.payment_receipt),
        )

        return JsonResponse({
            'success': True,
            'reference': reference,
            'subscription_id': sub.id,
        })

    except Exception as e:
        logger.exception("Manual payment recording failed")
        return JsonResponse(
            {'success': False, 'error': f'Server error: {e}'}, status=500
        )





# ============================================
# PAYMENT VERIFICATION (super-admin only)
# ============================================

@login_required
@staff_member_required
def pending_payments(request):
    """List of pending manual payments awaiting verification."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        messages.error(request, "You don't have access to this page.")
        return redirect('/dashboard/')

    pending = (
        Subscription.objects
        .filter(status='pending', payment_method__isnull=False)
        .exclude(payment_method='mpesa')      # skip unverified STK rows
        .exclude(payment_method='')
        .select_related('company', 'plan', 'reviewed_by')
        .order_by('-created_at')
    )

    # Show only those with a receipt or a message
    pending = pending.exclude(payment_reference='')

    context = {
        'pending': pending,
        'pending_count': pending.count(),
        'page_title': 'Verify Payments',
        'page_subtitle': 'Pending manual payments',
    }
    return render(request, 'superadmin/pending_payments.html', context)


@login_required
@staff_member_required
@require_POST
def approve_payment(request, sub_id):
    """Approve a pending manual payment → activate subscription."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        messages.error(request, "You don't have permission to approve payments.")
        return redirect('companies:pending-payments') # or wherever the list is

    sub = get_object_or_404(
        Subscription.objects.select_related('company', 'plan'),
        pk=sub_id,
    )

    if sub.status != 'pending':
        return JsonResponse({'success': False, 'error': 'Already reviewed.'}, status=400)

    company = sub.company

    # Expire other active subs
    company.subscriptions.filter(status='active').exclude(pk=sub.pk).update(status='expired')

    sub.status       = 'active'
    sub.reviewed_by  = request.user
    sub.reviewed_at  = timezone.now()
    sub.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    # Sync Company row
    company.plan               = sub.plan
    company.subscription_start = sub.start_date
    company.subscription_end   = sub.end_date
    company.status             = 'active'
    company.is_active          = True
    company.save(update_fields=[
        'plan', 'subscription_start', 'subscription_end', 'status', 'is_active'
    ])

    messages.success(
        request,
        f'Approved: {company.name} → {sub.plan.display_name}.'
    )
    return redirect('companies:pending-payments')


@login_required
@staff_member_required
@require_POST
def reject_payment(request, sub_id):
    """Reject a pending manual payment."""
    if not _is_super_admin(request.user) and not request.user.is_staff:
        return JsonResponse({'success': False, 'error': 'Access denied.'}, status=403)

    sub = get_object_or_404(Subscription, pk=sub_id)
    if sub.status != 'pending':
        return JsonResponse({'success': False, 'error': 'Already reviewed.'}, status=400)

    sub.status      = 'cancelled'
    sub.reviewed_by = request.user
    sub.reviewed_at = timezone.now()
    sub.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])

    messages.warning(
        request,
        f'Rejected: {sub.company.name} — {sub.plan.display_name}.'
    )
    return redirect('companies:pending-payments')


def _pending_payments_count():
    """Used by the settings view to render the notification badge."""
    try:
        return (
            Subscription.objects
            .filter(status='pending')
            .exclude(payment_method__in=['', 'mpesa'])
            .count()
        )
    except Exception:
        return 0



# ============================================
# M-PESA STK PUSH — INITIATE (via per-company MpesaConfig)
# ============================================

# ============================================
# M-PESA STK PUSH — INITIATE (HUB / SUBSCRIPTION)
# ============================================

@login_required
@require_POST
def company_payments_initiate(request, pk):
    """
    Initiate an STK Push for a subscription payment.

    Subscriptions are paid **to the hub** (RS AFRICA), not to the tenant —
    so this uses the hub's `SystemSetting.PAYMENT_MPESA_*` credentials,
    NOT the tenant's `MpesaConfig` (which is for POS sales).
    """
    try:
        from apps.mpesa.models import MpesaTransaction
        from apps.mpesa.services import initiate_payment
        from types import SimpleNamespace

        company = get_object_or_404(Company, pk=pk)

        if not _is_super_admin(request.user):
            if getattr(request.user, 'company_id', None) != company.id:
                return JsonResponse(
                    {'success': False, 'error': 'Access denied.'}, status=403
                )

        try:
            payload = json.loads(request.body.decode() or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

        plan_id = payload.get('plan_id')
        phone   = (payload.get('phone') or '').strip()

        if not plan_id or not phone:
            return JsonResponse(
                {'success': False, 'error': 'Plan and phone are required.'}, status=400
            )

        plan = get_object_or_404(Plan, pk=plan_id)

        # ---------- Read HUB M-Pesa settings (RS AFRICA's till) ----------
        provider = (SystemSetting.get_setting('PAYMENT_MPESA_PROVIDER', 'daraja') or 'daraja').strip().lower()

        if provider == 'daraja':
            cfg = SimpleNamespace(
                provider='daraja',
                environment=SystemSetting.get_setting('PAYMENT_MPESA_ENVIRONMENT', 'sandbox') or 'sandbox',
                consumer_key=SystemSetting.get_setting('PAYMENT_MPESA_CONSUMER_KEY', '') or '',
                consumer_secret=SystemSetting.get_setting('PAYMENT_MPESA_CONSUMER_SECRET', '') or '',
                shortcode=SystemSetting.get_setting('PAYMENT_MPESA_SHORTCODE', '') or '',
                passkey=SystemSetting.get_setting('PAYMENT_MPESA_PASSKEY', '') or '',
                callback_url=SystemSetting.get_setting('PAYMENT_MPESA_CALLBACK_URL', '') or 'https://fieldmax.shop/mpesa/callback/',
                shortcode_type=SystemSetting.get_setting('PAYMENT_MPESA_SHORTCODE_TYPE', 'paybill') or 'paybill',
                account_reference='SUB',
                is_active=True,
            )
        elif provider == 'kopokopo':
            cfg = SimpleNamespace(
                provider='kopokopo',
                environment='production',
                kopokopo_client_id=SystemSetting.get_setting('PAYMENT_KOPOKOPO_CLIENT_ID', '') or '',
                kopokopo_client_secret=SystemSetting.get_setting('PAYMENT_KOPOKOPO_CLIENT_SECRET', '') or '',
                kopokopo_till_number=SystemSetting.get_setting('PAYMENT_KOPOKOPO_TILL', '') or '',
                kopokopo_webhook_secret=SystemSetting.get_setting('PAYMENT_KOPOKOPO_WEBHOOK_SECRET', '') or '',
                callback_url=SystemSetting.get_setting('PAYMENT_KOPOKOPO_CALLBACK_URL', '') or 'https://fieldmax.shop/mpesa/kopokopo/callback/',
                account_reference='SUB',
                is_active=True,
            )
        else:
            return JsonResponse(
                {'success': False, 'error': f'Unsupported provider: {provider}'},
                status=400,
            )

        # ---------- Validate required hub credentials ----------
        if provider == 'daraja':
            missing = [k for k in ('consumer_key', 'consumer_secret', 'shortcode', 'passkey')
                       if not getattr(cfg, k)]
            if missing:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'Hub M-Pesa Daraja credentials are incomplete. '
                        f'Missing: {", ".join(missing)}. '
                        'Set them in Settings → Payment → M-Pesa API Integration.'
                    ),
                }, status=400)

            if not cfg.callback_url:
                return JsonResponse({
                    'success': False,
                    'error': (
                        'Hub callback URL is missing. '
                        'Set it in Settings → Payment → Callback URL.'
                    ),
                }, status=400)

        # ---------- Create pending Subscription ----------
        start_dt = timezone.now()
        end_dt = _compute_end_date(plan, start_dt)

        sub = Subscription.objects.create(
            company=company,
            plan=plan,
            start_date=start_dt,
            end_date=end_dt,
            status='pending',
            payment_method='mpesa',
            payment_reference='',
        )

        invoice_number = f"CO{company.id}-SUB{sub.id}-{uuid.uuid4().hex[:6].upper()}"

        # ---------- Call the provider ----------
        try:
            data = initiate_payment(
                cfg,
                phone=phone,
                amount=plan.price,
                account_reference=invoice_number,
                description=f"{company.name} subscription",
            )
        except Exception as e:
            sub.status = 'cancelled'
            sub.save(update_fields=['status'])
            logger.error("Hub STK push failed for sub %s: %s", sub.id, e)
            return JsonResponse({'success': False, 'error': str(e)}, status=502)

        provider_ref = data.get('provider_ref') or ''
        raw = data.get('raw') or {}
        merchant_id = raw.get('MerchantRequestID', '') if isinstance(raw, dict) else ''

        # ---------- Record MpesaTransaction ----------
        # The `company` is the paying tenant (record of who pays),
        # but `mpesa_config=None` — this was a HUB payment.
        tx = MpesaTransaction.objects.create(
            company=company,
            branch=None,
            mpesa_config=None,
            provider=provider,
            provider_ref=provider_ref or invoice_number,
            merchant_request_id=merchant_id,
            phone=phone,
            amount=plan.price,
            status='pending',
            account_reference=invoice_number,
        )

        sub.payment_reference = provider_ref or invoice_number
        sub.save(update_fields=['payment_reference'])

        logger.info(
            "HUB STK push sent: sub=%s tx=%s provider=%s ref=%s invoice=%s",
            sub.id, tx.id, provider, provider_ref, invoice_number,
        )

        return JsonResponse({
            'success': True,
            'reference': sub.payment_reference,
            'invoice_number': invoice_number,
            'checkout_request_id': provider_ref,
            'transaction_id': tx.id,
            'provider': provider,
            'message': f'STK Push sent to {phone}. Enter your PIN.',
        })

    except Exception as e:
        logger.exception("Payment initiate failed")
        return JsonResponse(
            {'success': False, 'error': f'Server error: {e}'}, status=500
        )




# ============================================
# M-PESA STK PUSH — STATUS POLL
# ============================================

@login_required
@require_GET
def company_payments_status(request, pk):
    """
    Poll payment status — check MpesaTransaction first (new flow),
    then Subscription (old flow).
    """
    company = get_object_or_404(Company, pk=pk)
    reference = request.GET.get('ref', '').strip()

    if not reference:
        return JsonResponse({'status': 'failed', 'message': 'Missing reference.'})

    # ---------- 1. MpesaTransaction (new flow) ----------
    try:
        from apps.mpesa.models import MpesaTransaction
        tx = MpesaTransaction.objects.filter(
            company=company,
            provider_ref=reference,
        ).first()

        if tx:
            if tx.status == 'success':
                return JsonResponse({
                    'status': 'success',
                    'reference': reference,
                    'mpesa_code': tx.mpesa_code,
                    'message': 'Payment confirmed.',
                })
            if tx.status in ('failed', 'cancelled', 'timeout'):
                return JsonResponse({
                    'status': 'failed',
                    'reference': reference,
                    'message': tx.result_desc or 'Payment was cancelled or failed.',
                })
            return JsonResponse({'status': 'pending', 'reference': reference})
    except Exception:
        pass

    # ---------- 2. Subscription (old flow) ----------
    sub = Subscription.objects.filter(
        company=company, payment_reference=reference,
    ).order_by('-created_at').first()

    if not sub:
        sub = Subscription.objects.filter(
            company=company,
            payment_reference__startswith=f"{reference}|",
        ).order_by('-created_at').first()

    if not sub:
        sub = Subscription.objects.filter(
            company=company,
            payment_reference__icontains=reference,
        ).order_by('-created_at').first()

    if not sub:
        return JsonResponse({'status': 'failed', 'message': 'Unknown reference.'})

    if sub.status == 'active':
        return JsonResponse({'status': 'success', 'reference': reference, 'message': 'Payment confirmed.'})

    if sub.status in ('cancelled', 'expired'):
        return JsonResponse({'status': 'failed', 'reference': reference, 'message': 'Payment was cancelled or failed.'})

    return JsonResponse({'status': 'pending', 'reference': reference})




    
# ============================================
# M-PESA STK PUSH — CALLBACK (KCB BUNI)
# ============================================
@csrf_exempt
@require_POST
def company_payments_callback(request):
    """
    Global KCB Buni callback. Handles BOTH payload shapes:

    A) Flat / wrapped (KCB → your app directly):
       { "CheckoutRequestID": "ws_CO_...", "ResultCode": "0", ... }

    B) Safaricom Daraja nested (KCB relays from M-Pesa):
       {
         "Body": {
           "stkCallback": {
             "MerchantRequestID": "...",
             "CheckoutRequestID": "ws_CO_...",
             "ResultCode": 0,
             "ResultDesc": "...",
             "CallbackMetadata": {
               "Item": [
                 {"Name": "Amount", "Value": 10.0},
                 {"Name": "MpesaReceiptNumber", "Value": "UIG6170AQ4"},
                 {"Name": "PhoneNumber", "Value": 254722527955},
                 ...
               ]
             }
           }
         }
       }
    """
    # ---------- Parse body ----------
    try:
        payload = json.loads(request.body.decode() or '{}')
    except json.JSONDecodeError:
        logger.warning("KCB callback: invalid JSON: %s", request.body[:500])
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON'})

    logger.info("KCB CALLBACK RECEIVED: %s", json.dumps(payload, indent=2))

    # ---------- Normalize payload across shapes ----------
    body = payload

    # Unwrap Safaricom's outer "Body"
    if isinstance(body.get('Body'), dict):
        body = body['Body']

    # Unwrap Safaricom's "stkCallback"
    if isinstance(body.get('stkCallback'), dict):
        body = body['stkCallback']

    # Unwrap KCB's "response" / "data"
    if isinstance(body.get('response'), dict):
        body = body['response']
    elif isinstance(body.get('data'), dict):
        body = body['data']

    # ---------- Extract metadata (Safaricom style) ----------
    metadata = {}
    cb_meta = body.get('CallbackMetadata') or {}
    items = cb_meta.get('Item') if isinstance(cb_meta, dict) else None
    if isinstance(items, list):
        for it in items:
            if isinstance(it, dict) and 'Name' in it:
                metadata[it['Name']] = it.get('Value')

    # ---------- Extract fields (fall back to metadata) ----------
    checkout_id = (
        body.get('CheckoutRequestID')
        or body.get('checkoutRequestID')
        or body.get('MerchantRequestID')
        or body.get('merchantRequestID')
        or ''
    )
    invoice_number = (
        body.get('InvoiceNumber')
        or body.get('invoiceNumber')
        or body.get('AccountReference')
        or body.get('accountReference')
        or ''
    )
    result_code = str(
        body.get('ResultCode')
        if body.get('ResultCode') is not None
        else body.get('ResponseCode')
        if body.get('ResponseCode') is not None
        else body.get('resultCode')
        if body.get('resultCode') is not None
        else ''
    )
    result_desc = (
        body.get('ResultDesc')
        or body.get('ResponseDescription')
        or body.get('resultDesc')
        or ''
    )
    receipt = (
        body.get('MpesaReceiptNumber')
        or body.get('mpesaReceiptNumber')
        or metadata.get('MpesaReceiptNumber')
        or ''
    )
    amount = metadata.get('Amount') or body.get('Amount') or body.get('TransactionAmount')
    phone  = metadata.get('PhoneNumber') or body.get('PhoneNumber') or body.get('Msisdn') or ''

    # ============================================
    # STEP 1 — Try to find a matching MpesaTransaction (new flow)
    # ============================================
    try:
        from apps.mpesa.models import MpesaTransaction
    except Exception:
        MpesaTransaction = None

    tx = None
    if MpesaTransaction and checkout_id:
        # Exact match on provider_ref (fresh callback)
        tx = (
            MpesaTransaction.objects
            .filter(provider_ref=checkout_id)
            .select_related('company', 'mpesa_config')
            .first()
        )
        # Prefix match — retry after receipt was appended
        if not tx:
            tx = (
                MpesaTransaction.objects
                .filter(provider_ref__startswith=f"{checkout_id}|")
                .select_related('company', 'mpesa_config')
                .first()
            )
        # Fallback: account_reference (invoice number) embedded
        if not tx and invoice_number:
            tx = (
                MpesaTransaction.objects
                .filter(account_reference__icontains=invoice_number)
                .select_related('company', 'mpesa_config')
                .first()
            )

    # ============================================
    # STEP 2 — If we found a MpesaTransaction, update it
    # ============================================
    if tx:
        is_success = (result_code == '0')

        # Idempotent — skip if already finalized
        if not tx.is_final():
            if is_success:
                tx.mark_success(
                    mpesa_code=receipt or tx.mpesa_code,
                    amount=amount if amount is not None else tx.amount,
                    phone=str(phone) if phone else tx.phone,
                    result_desc=result_desc or 'Success',
                    raw_callback=payload,
                )
            else:
                tx.mark_failed(
                    result_desc=result_desc or 'Failed',
                    raw_callback=payload,
                )

        # ---------- Link the pending Subscription (if any) ----------
        if tx.status == 'success':
            try:
                from apps.plans.models import Subscription
                company = tx.company

                sub = None

                # Match by payment_reference = tx.provider_ref
                if tx.provider_ref:
                    sub = Subscription.objects.filter(
                        company=company,
                        payment_reference=tx.provider_ref,
                        status='pending',
                    ).order_by('-created_at').first()

                # Prefix match
                if not sub and tx.provider_ref:
                    sub = Subscription.objects.filter(
                        company=company,
                        payment_reference__startswith=f"{tx.provider_ref}|",
                        status='pending',
                    ).order_by('-created_at').first()

                # Fallback — account_reference embedded
                if not sub and tx.account_reference:
                    sub = Subscription.objects.filter(
                        company=company,
                        payment_reference__icontains=tx.account_reference,
                        status='pending',
                    ).order_by('-created_at').first()

                if sub:
                    # Expire other active subs
                    (
                        company.subscriptions
                        .filter(status='active')
                        .exclude(pk=sub.pk)
                        .update(status='expired')
                    )

                    now = timezone.now()
                    if not sub.start_date:
                        sub.start_date = now
                    if not sub.end_date:
                        sub.end_date = _compute_end_date(sub.plan, sub.start_date)

                    sub.status = 'active'
                    # Append receipt to reference (idempotent)
                    if receipt and f"|{receipt}" not in (sub.payment_reference or ''):
                        sub.payment_reference = f"{sub.payment_reference or tx.provider_ref}|{receipt}"
                    sub.save(update_fields=[
                        'status', 'start_date', 'end_date', 'payment_reference',
                    ])

                    # Sync Company row
                    company.plan = sub.plan
                    company.subscription_start = sub.start_date
                    company.subscription_end = sub.end_date
                    company.status = 'active'
                    company.is_active = True
                    company.save(update_fields=[
                        'plan', 'subscription_start', 'subscription_end',
                        'status', 'is_active',
                    ])

                    logger.info(
                        "Subscription #%s activated for %s via MpesaTransaction #%s (receipt=%s)",
                        sub.id, company.name, tx.id, receipt,
                    )
            except Exception:
                logger.exception("Failed to activate subscription from MpesaTransaction %s", tx.id)

        return JsonResponse({
            'transactionID': receipt or checkout_id or 'N/A',
            'statusCode': '0',
            'statusMessage': 'Notification received',
            'ResultCode': 0,
            'ResultDesc': 'Accepted',
        })

    # ============================================
    # STEP 3 — Fallback: old flow — look up by Subscription.payment_reference
    # ============================================
    sub = None
    if checkout_id:
        sub = (
            Subscription.objects
            .filter(payment_reference=checkout_id)
            .select_related('company', 'plan')
            .first()
        )
        if not sub:
            sub = (
                Subscription.objects
                .filter(payment_reference__startswith=f"{checkout_id}|")
                .select_related('company', 'plan')
                .first()
            )
    if not sub and invoice_number:
        sub = (
            Subscription.objects
            .filter(payment_reference__icontains=invoice_number)
            .select_related('company', 'plan')
            .first()
        )

    if not sub:
        logger.warning("KCB callback: no matching tx or subscription. payload=%s", payload)
        return JsonResponse({'status': 'error', 'message': 'Unknown reference'})

    company = sub.company

    # ---------- Activate or cancel (old flow) ----------
    if result_code == '0':
        # SUCCESS
        (
            company.subscriptions
            .filter(status='active')
            .exclude(pk=sub.pk)
            .update(status='expired')
        )

        now = timezone.now()
        if not sub.start_date:
            sub.start_date = now
        if not sub.end_date:
            sub.end_date = _compute_end_date(sub.plan, sub.start_date)

        sub.status = 'active'
        current_ref = sub.payment_reference or ''
        if receipt and f"|{receipt}" not in current_ref:
            sub.payment_reference = f"{current_ref}|{receipt}"

        sub.save(update_fields=['status', 'start_date', 'end_date', 'payment_reference'])

        # Sync Company row
        company.plan = sub.plan
        company.subscription_start = sub.start_date
        company.subscription_end = sub.end_date
        company.status = 'active'
        company.is_active = True
        company.save(update_fields=[
            'plan', 'subscription_start', 'subscription_end',
            'status', 'is_active',
        ])

        logger.info(
            "KCB payment SUCCESS (old flow) for company=%s sub=%s receipt=%s",
            company.id, sub.id, receipt,
        )
    else:
        if sub.status == 'pending':
            sub.status = 'cancelled'
            sub.save(update_fields=['status'])

        logger.info(
            "KCB payment FAILED for company=%s sub=%s ResultCode=%s ResultDesc=%s",
            company.id, sub.id, result_code, result_desc,
        )

    return JsonResponse({
        'transactionID': receipt or checkout_id or 'N/A',
        'statusCode': '0',
        'statusMessage': 'Notification received',
        'ResultCode': 0,
        'ResultDesc': 'Accepted',
    })


# ============================================
# M-PESA STK PUSH — DEV CONFIRM
# ============================================

@login_required
@require_POST
def company_payments_dev_confirm(request, pk):
    """
    DEV ONLY — flips the latest pending subscription to active.
    Never enable this in production.
    """
    if not settings.DEBUG:
        return JsonResponse({'success': False, 'error': 'Not allowed.'}, status=403)

    company = get_object_or_404(Company, pk=pk)
    reference = request.POST.get('ref') or request.GET.get('ref', '').strip()

    sub = Subscription.objects.filter(
        company=company,
        payment_reference=reference,
        status='pending',
    ).first()

    if not sub:
        return JsonResponse(
            {'success': False, 'error': 'No pending subscription found.'},
            status=404,
        )

    company.subscriptions.filter(status='active').exclude(pk=sub.pk).update(status='expired')
    sub.status = 'active'
    sub.save(update_fields=['status'])

    company.plan = sub.plan
    company.subscription_start = sub.start_date
    company.subscription_end = sub.end_date
    company.status = 'active'
    company.is_active = True
    company.save(update_fields=[
        'plan', 'subscription_start', 'subscription_end', 'status', 'is_active',
    ])

    return JsonResponse({'success': True, 'message': 'Marked as paid.'})
