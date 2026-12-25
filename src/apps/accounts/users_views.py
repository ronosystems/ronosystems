# apps/accounts/users_views.py
"""
SUPER ADMIN - GLOBAL USERS CRUD
"""
import json
from datetime import timedelta

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db import transaction
from django.db.models import BooleanField, Case, Q, Value, When
from django.utils import timezone

from apps.companies.models import Company
from apps.companies.business_types import BUSINESS_TYPE_ROLES, BusinessTypeEnum
from apps.accounts.models import Membership

User = get_user_model()

# Online if the user was active within this many minutes
ONLINE_WINDOW_MINUTES = 2


def _is_super_admin(user):
    return user.is_authenticated and (
        user.is_superuser or getattr(user, 'role', '') == 'super_admin'
    )


SUPER_ADMIN_ROLES = [
    ('super_admin', 'Super Admin - Platform Boss'),
    ('company_admin', 'Company Admin - Boss wa Company'),
    ('company_manager', 'Company Manager'),
    ('company_staff', 'Company Staff'),
    ('cashier', 'Cashier'),
    ('technician', 'Technician'),
    ('sales', 'Sales'),
    ('mpesa_agent', 'Mpesa Agent'),
    ('customer', 'Customer'),
    ('chairperson', 'Chairperson'),
    ('vice_chairperson', 'Vice Chairperson'),
    ('treasurer', 'Treasurer'),
    ('secretary', 'Secretary'),
    ('vice_secretary', 'Vice Secretary'),
    ('loan_officer', 'Loan Officer'),
    ('company_agent', 'Company Agent'),
    ('company_cashier', 'Company Cashier'),
    ('coopted_member', 'Co-opted Member'),
    ('member', 'Member'),
]


# ============================================
# LIST
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_list(request):
    request.session['users_last_seen'] = timezone.now().isoformat()

    companies = Company.objects.filter(is_active=True).order_by('name')

    search = request.GET.get('search', '').strip()
    company_filter = request.GET.get('company', '').strip()
    role_filter = request.GET.get('role', '').strip()
    status_filter = request.GET.get('status', '').strip()

    online_cutoff = timezone.now() - timedelta(minutes=ONLINE_WINDOW_MINUTES)

    users = (
        User.objects.all()
        .select_related('company')
        .prefetch_related('memberships__company', 'memberships__branch')
        .annotate(
            online=Case(
                When(last_activity__gte=online_cutoff, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .order_by('-date_joined')
    )

    if search:
        users = users.filter(
            Q(username__icontains=search) |
            Q(first_name__icontains=search) |
            Q(last_name__icontains=search) |
            Q(email__icontains=search) |
            Q(phone__icontains=search)
        )
    if company_filter:
        users = users.filter(
            Q(company_id=company_filter) | Q(memberships__company_id=company_filter)
        ).distinct()
    if role_filter:
        users = users.filter(
            Q(memberships__role=role_filter) | Q(role=role_filter)
        ).distinct()
    if status_filter == 'active':
        users = users.filter(is_active=True)
    elif status_filter == 'inactive':
        users = users.filter(is_active=False)

    context = {
        'users': users,
        'companies': companies,
        'roles': SUPER_ADMIN_ROLES,
        'search': search,
        'company_filter': company_filter,
        'role_filter': role_filter,
        'status_filter': status_filter,
        'stats': {
            'total': User.objects.count(),
            'active': User.objects.filter(is_active=True).count(),
            'inactive': User.objects.filter(is_active=False).count(),
            'super_admins': User.objects.filter(role='super_admin').count(),
            'company_admins': User.objects.filter(role='company_admin').count(),
        },
    }
    return render(request, 'accounts/users_list.html', context)


# ============================================
# CREATE
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_create(request):
    companies = Company.objects.filter(is_active=True).order_by('name')

    def form_context(extra=None):
        ctx = {
            'companies': companies,
            'roles': SUPER_ADMIN_ROLES,
            'detail_user': None,
            'is_edit': False,
            'form_mode': 'create',
        }
        if extra:
            ctx.update(extra)
        return ctx

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '')
        password2 = request.POST.get('password2', '')
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        role = request.POST.get('role', 'company_staff')
        company_id = request.POST.get('company', '')
        staff_id = request.POST.get('staff_id', '').strip()

        preserved = {
            'username': username,
            'email': email,
            'first_name': first_name,
            'last_name': last_name,
            'phone': phone,
            'role': role,
            'company': company_id,
            'staff_id': staff_id,
        }

        if not username or not email or not password:
            messages.error(request, "Username, Email and Password are required.")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

        if password != password2:
            messages.error(request, "Passwords do not match.")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

        if User.objects.filter(username=username).exists():
            messages.error(request, f"Username '{username}' already exists.")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

        if User.objects.filter(email=email).exists():
            messages.error(request, f"Email '{email}' already exists.")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

        company = None
        if company_id:
            company = Company.objects.filter(id=company_id).first()

        if role != 'super_admin' and not company:
            messages.error(request, "Please select a Company for this user.")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    username=username,
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    phone=phone,
                    role=role,
                    company=company,
                )
                if hasattr(user, 'staff_id') and staff_id:
                    user.staff_id = staff_id
                    user.save(update_fields=['staff_id'])

                if company:
                    Membership.objects.update_or_create(
                        user=user,
                        company=company,
                        defaults={
                            'role': role,
                            'is_primary': True,
                            'is_active': True,
                        },
                    )

            if role == 'company_admin' and company:
                messages.success(
                    request,
                    f"'{username}' is now Company Admin of {company.name}.",
                )
            else:
                messages.success(request, f"User '{username}' created.")
            return redirect('accounts:user-list')

        except Exception as e:
            messages.error(request, f"Error creating user: {e}")
            return render(request, 'accounts/users_form.html',
                          form_context({'preserved': preserved}))

    return render(request, 'accounts/users_form.html', form_context())


# ============================================
# DETAIL
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_detail(request, user_id):
    user = get_object_or_404(User, id=user_id)
    if request.method == 'POST' and request.POST.get('delete_membership'):
        membership_id = request.POST.get('membership_id')
        membership = get_object_or_404(Membership, id=membership_id, user=user)
        company_name = membership.company.name if getattr(membership, 'company', None) else 'company'
        membership.delete()
        messages.success(request, f"Removed {user.username} from {company_name}.")
        return redirect('accounts:user-detail', user_id=user.id)

    if request.method == 'POST' and request.POST.get('add_membership'):
        company_id = request.POST.get('company_id', '').strip()
        role = request.POST.get('role', 'company_staff').strip() or 'company_staff'
        is_primary = request.POST.get('is_primary') == 'on'
        company = Company.objects.filter(id=company_id).first()
        if company:
            allowed = [r[0] for r in BusinessTypeEnum.get_allowed_roles(company.business_type)]
            if role not in allowed:
                messages.error(request, f"Role '{role}' is not allowed for {getattr(company.business_type, 'name', company.business_type)} (Company: {company.name}).")
                return redirect('accounts:user-detail', user_id=user.id)
        if not company:
            messages.error(request, "Select a valid company.")
        else:
            with transaction.atomic():
                if is_primary:
                    Membership.objects.filter(user=user, is_primary=True).update(is_primary=False)
                m, created = Membership.objects.update_or_create(
                    user=user, company=company,
                    defaults={'role': role, 'is_active': True, 'is_primary': is_primary},
                )
            if created:
                messages.success(request, f"Membership created: {user.username} -> {company.name} ({role})")
            else:
                messages.success(request, f"Membership updated: {user.username} -> {company.name} ({role})")
        return redirect('accounts:user-detail', user_id=user.id)

    context = {
        'detail_user': user,
        'memberships': user.memberships.select_related('company', 'branch').order_by('-is_primary', '-created_at'),
        'companies': Company.objects.filter(is_active=True).order_by('name'),
        'roles': SUPER_ADMIN_ROLES,
        'companies_data_json': json.dumps([
            {'id': c.id, 'name': c.name, 'business_type': str(getattr(c, 'business_type', '') or '')}
            for c in Company.objects.filter(is_active=True).order_by('name')
        ]),
        'roles_by_type_json': json.dumps(BUSINESS_TYPE_ROLES),
    }
    return render(request, 'accounts/users_detail.html', context)


# ============================================
# EDIT
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_edit(request, user_id):
    user = get_object_or_404(User, id=user_id)
    companies = Company.objects.filter(is_active=True).order_by('name')

    if request.method == 'POST':
        old_company = user.company
        new_company_id = request.POST.get('company', '').strip()
        new_role = request.POST.get('role', user.role)

        user.first_name = request.POST.get('first_name', user.first_name).strip()
        user.last_name = request.POST.get('last_name', user.last_name).strip()
        user.email = request.POST.get('email', user.email).strip().lower()
        user.phone = request.POST.get('phone', user.phone).strip()
        user.role = new_role
        if hasattr(user, 'staff_id'):
            user.staff_id = request.POST.get(
                'staff_id', getattr(user, 'staff_id', '')
            ).strip()

        new_company = None
        if new_company_id:
            new_company = Company.objects.filter(id=new_company_id).first()
            user.company = new_company
        else:
            if new_role == 'super_admin':
                user.company = None
            else:
                messages.error(
                    request,
                    "Please select a Company - only Super Admin can have no company.",
                )
                return render(request, 'accounts/users_form.html', {
                    'companies': companies,
                    'roles': SUPER_ADMIN_ROLES,
                    'detail_user': user,
                    'is_edit': True,
                    'form_mode': 'edit',
                })

        try:
            with transaction.atomic():
                # Saving the user triggers the Chama signal automatically!
                user.save()

                if new_company and new_company != old_company:
                    Membership.objects.filter(
                        user=user, company=old_company, is_primary=True
                    ).update(is_primary=False, is_active=False)

                    Membership.objects.filter(user=user, is_primary=True).update(
                        is_primary=False
                    )

                    Membership.objects.update_or_create(
                        user=user,
                        company=new_company,
                        defaults={
                            'role': new_role,
                            'is_active': True,
                            'is_primary': True,
                        },
                    )
                    messages.success(
                        request,
                        f"User moved from {old_company} to {new_company}.",
                    )
                elif new_company:
                    Membership.objects.filter(
                        user=user, company=new_company
                    ).update(role=new_role)

                new_password = request.POST.get('password', '')
                if new_password:
                    user.set_password(new_password)
                    user.save(update_fields=['password'])

            messages.success(request, f"User '{user.username}' updated.")
            return redirect('accounts:user-list')

        except Exception as e:
            messages.error(request, f"Error updating user: {e}")
            return render(request, 'accounts/users_form.html', {
                'companies': companies,
                'roles': SUPER_ADMIN_ROLES,
                'detail_user': user,
                'is_edit': True,
                'form_mode': 'edit',
            })

    context = {
        'companies': companies,
        'roles': SUPER_ADMIN_ROLES,
        'detail_user': user,
        'is_edit': True,
        'form_mode': 'edit',
    }
    return render(request, 'accounts/users_form.html', context)


# ============================================
# ASSIGN COMPANY ADMIN
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def assign_company_admin(request, user_id):
    user = get_object_or_404(User, id=user_id)
    companies = Company.objects.filter(is_active=True).order_by('name')

    if request.method == 'POST':
        company_id = request.POST.get('company', '').strip()
        company = Company.objects.filter(id=company_id).first()
        if not company:
            messages.error(request, "Select a company.")
            return render(request, 'accounts/assign_company_admin.html', {
                'detail_user': user,
                'companies': companies,
            })

        try:
            with transaction.atomic():
                user.company = company
                user.role = 'company_admin'
                user.save(update_fields=['company', 'role'])

                Membership.objects.filter(user=user, is_primary=True).update(
                    is_primary=False
                )

                Membership.objects.update_or_create(
                    user=user,
                    company=company,
                    defaults={
                        'role': 'company_admin',
                        'is_active': True,
                        'is_primary': True,
                    },
                )

            messages.success(
                request,
                f"'{user.username}' is now Company Admin of {company.name}.",
            )
            return redirect('accounts:user-list')

        except Exception as e:
            messages.error(request, f"Error assigning company admin: {e}")

    return render(request, 'accounts/assign_company_admin.html', {
        'detail_user': user,
        'companies': companies,
    })


# ============================================
# COMPANY USERS (Filtered by specific company)
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def company_users(request, company_id):
    company = get_object_or_404(Company, id=company_id)

    online_cutoff = timezone.now() - timedelta(minutes=ONLINE_WINDOW_MINUTES)

    users = (
        User.objects.filter(
            Q(company=company) | Q(memberships__company=company)
        )
        .select_related('company')
        .prefetch_related('memberships__company', 'memberships__branch')
        .annotate(
            online=Case(
                When(last_activity__gte=online_cutoff, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .distinct()
        .order_by('-date_joined')
    )

    context = {
        'company': company,
        'users': users,
        'roles': SUPER_ADMIN_ROLES,
        'search': '',
        'company_filter': str(company.id),
        'role_filter': '',
        'status_filter': '',
        'stats': {
            'total': users.count(),
            'active': users.filter(is_active=True).count(),
            'inactive': users.filter(is_active=False).count(),
            'super_admins': users.filter(role='super_admin').count(),
            'company_admins': users.filter(role='company_admin').count(),
        },
        'companies': Company.objects.filter(is_active=True).order_by('name'),
    }

    return render(request, 'accounts/users_list.html', context)


# ============================================
# TOGGLE STATUS
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_toggle_status(request, user_id):
    user = get_object_or_404(User, id=user_id)
    if user.id == request.user.id:
        messages.error(request, "You cannot deactivate yourself.")
        return redirect('accounts:user-list')

    if request.method == 'POST':
        user.is_active = not user.is_active
        user.save(update_fields=['is_active'])  # Triggers the signal to sync status

        Membership.objects.filter(user=user).update(is_active=user.is_active)

        status = "activated" if user.is_active else "deactivated"
        messages.success(request, f"User '{user.username}' {status}.")

    return redirect('accounts:user-list')


# ============================================
# DELETE (Hard Delete)
# ============================================
@login_required
@user_passes_test(_is_super_admin)
def user_delete(request, user_id):
    user = get_object_or_404(User, id=user_id)
    if user.id == request.user.id:
        messages.error(request, "You cannot delete yourself.")
        return redirect('accounts:user-list')

    if request.method == 'POST':
        username = user.username
        # Hard delete triggers CASCADE for Memberships and Chama Members
        user.delete()

        messages.success(
            request,
            f"User '{username}' and all associated data permanently deleted.",
        )
        return redirect('accounts:user-list')

    return render(request, 'accounts/users_delete_confirm.html', {
        'detail_user': user,
    })