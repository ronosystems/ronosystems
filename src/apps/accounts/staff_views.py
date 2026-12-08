# apps/accounts/staff_views.py

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.conf import settings
from django.utils.crypto import get_random_string
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from django.contrib.auth.tokens import default_token_generator
from django.urls import reverse
from apps.companies.support_utils import get_active_company
from apps.companies.models import Branch
from .models import User, Membership


# ============================================
# DOMAIN / RESET LINK HELPERS
# ============================================
# PRIORITY:
# 1. Company custom domain verified -> example.shop
# 2. Current request domain -> kama uko example.shop, tumia example.shop
# 3. MUHIMU: Usiwahi tengeneza {subdomain}.ronosystems.onrender.com

def _get_reset_link(request, company, uid, token):
    custom = getattr(company, 'custom_domain', None)
    verified = getattr(company, 'domain_verified', False)
    if custom and verified:
        host = custom.strip().replace('http://', '').replace('https://', '').strip('/')
    else:
        host = request.get_host()
        if host.endswith('.onrender.com') and host.count('.') > 2:
            host = getattr(settings, 'SYSTEM_DOMAIN', 'ronosystems.onrender.com')
            host = host.replace('http://', '').replace('https://', '').strip('/')

    protocol = 'http' if ('localhost' in host or '127.0.0.1' in host) else 'https'

    reset_path = reverse(
        'accounts:password_reset_confirm',
        kwargs={'uidb64': uid, 'token': token},
    )
    return f"{protocol}://{host}{reset_path}"


def _send_invite_email(request, company, membership, user, first_name, email, is_new_user):
    """
    Tuma invite email. Inarudisha (success, error_message).
    """
    try:
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        reset_link = _get_reset_link(request, company, uid, token)

        context = {
            'first_name': first_name,
            'company_name': company.name,
            'role': membership.get_role_display(),
            'username': membership.company_username,
            'email': email,
            'reset_link': reset_link,
            'is_new_user': is_new_user,
        }
        html_message = render_to_string('emails/staff_invite.html', context)
        plain_message = strip_tags(html_message)

        send_mail(
            f"You have been added to {company.name}",
            plain_message,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            html_message=html_message,
            fail_silently=False,
        )
        return True, None
    except Exception as e:
        return False, str(e)


# ============================================
# STAFF LIST
# ============================================

@login_required
def staff_list(request):
    """
    READ: List all staff members for the active company.
    """
    company, is_viewing_company = get_active_company(request)
    if not company:
        messages.error(request, "No active company selected.")
        return redirect('/dashboard/')

    NON_STAFF_ROLES = ['customer', 'guest', 'super_admin']

    memberships = Membership.objects.filter(
        company=company, is_active=True
    ).exclude(
        role__in=NON_STAFF_ROLES
    ).exclude(
        user__role__in=NON_STAFF_ROLES
    ).select_related('user', 'branch').order_by('-created_at')

    query = request.GET.get('q', '').strip()
    if query:
        memberships = memberships.filter(
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query) |
            Q(user__email__icontains=query) |
            Q(company_username__icontains=query)
        )

    context = {
        'company': company,
        'memberships': memberships,
        'query': query,
        'page_title': f'Staff - {company.name}',
    }
    return render(request, 'accounts/staff_list.html', context)


# ============================================
# STAFF CREATE
# ============================================

@login_required
def staff_create(request):
    """
    CREATE: Add a new member to the company.
    Sends an email invite with the generated username.
    Auto-generates a POS PIN for cashiers and displays it once.
    """
    company, _ = get_active_company(request)
    if not company:
        messages.error(request, "No active company selected.")
        return redirect('/dashboard/')

    allowed_roles = company.allowed_roles
    allowed_role_keys = [r[0] for r in allowed_roles]
    branches = Branch.objects.filter(company=company, is_active=True)

    def _render_form(form_data=None):
        return render(request, 'accounts/staff_form.html', {
            'company': company,
            'branches': branches,
            'role_choices': allowed_roles,
            'is_edit': False,
            'form_data': form_data,
        })

    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        phone = request.POST.get('phone', '').strip()
        role = request.POST.get('role', 'company_staff')
        branch_id = request.POST.get('branch')

        # --- Validation ---
        if role not in allowed_role_keys:
            messages.error(request, f"The role '{role}' is not valid for {company.business_type.name}.")
            return _render_form(request.POST)

        if not email or not first_name or not last_name:
            messages.error(request, "First Name, Last Name, and Email are required.")
            return _render_form(request.POST)

        branch = None
        if branch_id:
            branch = Branch.objects.filter(id=branch_id, company=company).first()

        try:
            with transaction.atomic():
                # 1. Resolve the User (create if new)
                user = User.objects.filter(email=email).first()
                is_new_user = False

                if not user:
                    user = User.objects.create_user(
                        email=email,
                        username=email,
                        password=get_random_string(32),
                        first_name=first_name,
                        last_name=last_name,
                        phone=phone,
                        is_active=True,
                    )
                    is_new_user = True
                elif Membership.objects.filter(user=user, company=company).exists():
                    messages.warning(request, f"{first_name} is already a member of {company.name}.")
                    return redirect('accounts:staff-list')

                # 2. Create the Membership (auto-generates company_username + POS PIN for cashiers)
                membership = Membership.objects.create(
                    user=user,
                    company=company,
                    branch=branch,
                    role=role,
                    is_active=True,
                )

                # 3. Sync branch + role to the User model
                user.branch = branch
                user.role = role
                user.save(update_fields=['branch', 'role'])

                if not user.memberships.exclude(pk=membership.pk).exists():
                    membership.is_primary = True
                    membership.save(update_fields=['is_primary'])

            # 4. Send the Invite Email
            success, err = _send_invite_email(
                request, company, membership, user, first_name, email, is_new_user
            )

            # 5. Show success + POS PIN (if cashier)
            if role == 'company_cashier':
                raw_pin = getattr(membership, '_raw_pin_for_display', None)
                if raw_pin:
                    messages.success(
                        request,
                        f"✅ {first_name} added as Cashier. "
                        f"POS PIN: <strong style='font-size: 1.4rem; letter-spacing: 4px; color: #fc5c00;'>{raw_pin}</strong> "
                        f"<br><small>Write this down and give it to the cashier. "
                        f"It will NOT be shown again. If lost, contact IT to reset.</small>"
                    )
                else:
                    messages.success(request, f"✅ {first_name} added as Cashier.")
            else:
                if success:
                    messages.success(
                        request,
                        f"✅ {first_name} added to {company.name}. "
                        f"An invitation email has been sent to {email}."
                    )
                else:
                    messages.warning(
                        request,
                        f"✅ {first_name} added to {company.name}. "
                        f"However, the email failed to send ({err}). "
                        f"Please give them their username: {membership.company_username}"
                    )

            # If PIN was shown, add email warning if email failed
            if role == 'company_cashier' and not success:
                messages.warning(
                    request,
                    f"⚠️ Email invite failed to send ({err}). "
                    f"Give the cashier their username: {membership.company_username}."
                )

            return redirect('accounts:staff-list')

        except Exception as e:
            messages.error(request, f"Error adding staff: {str(e)}")
            return _render_form(request.POST)

    return _render_form()


# ============================================
# STAFF RESEND INVITE
# ============================================

@login_required
def staff_resend_invite(request, membership_id):
    """
    Resend the invitation / password-reset email for an existing membership.
    """
    company, _ = get_active_company(request)
    if not company:
        messages.error(request, "No active company selected.")
        return redirect('/dashboard/')

    membership = get_object_or_404(
        Membership, id=membership_id, company=company, is_active=True
    )
    user = membership.user

    if request.method != 'POST':
        return redirect('accounts:staff-list')

    success, err = _send_invite_email(
        request, company, membership, user,
        user.first_name or user.username,
        user.email,
        is_new_user=False,
    )
    if success:
        messages.success(
            request,
            f"✅ Invitation re-sent to {user.email}. "
            f"A fresh reset link has been emailed."
        )
    else:
        messages.error(request, f"Failed to resend invite to {user.email}: {err}")

    return redirect('accounts:staff-list')


# ============================================
# STAFF EDIT
# ============================================

@login_required
def staff_edit(request, membership_id):
    """
    UPDATE: Edit an existing staff member's details.
    If the role changes to 'company_cashier' and no PIN exists,
    a PIN is generated and displayed.
    """
    company, _ = get_active_company(request)
    membership = get_object_or_404(Membership, id=membership_id, company=company)
    user = membership.user

    allowed_roles = company.allowed_roles
    allowed_role_keys = [r[0] for r in allowed_roles]

    if request.method == 'POST':
        role = request.POST.get('role', membership.role)

        if role not in allowed_role_keys:
            messages.error(request, f"The role '{role}' is not valid for {company.business_type.name}.")
            return render(request, 'accounts/staff_form.html', {
                'company': company,
                'membership': membership,
                'staff_user': user,
                'branches': Branch.objects.filter(company=company, is_active=True),
                'role_choices': allowed_roles,
                'is_edit': True
            })

        try:
            with transaction.atomic():
                # --- Update User details ---
                user.first_name = request.POST.get('first_name', user.first_name).strip()
                user.last_name = request.POST.get('last_name', user.last_name).strip()
                user.phone = (request.POST.get('phone') or user.phone or '').strip()

                # --- Update Membership details ---
                membership.role = role
                branch_id = request.POST.get('branch')

                if branch_id:
                    new_branch = Branch.objects.filter(id=branch_id, company=company).first()
                    membership.branch = new_branch
                    user.branch = new_branch
                else:
                    membership.branch = None
                    user.branch = None

                user.role = role
                user.save()
                membership.save()

            # Show PIN if role is cashier and PIN exists
            if role == 'company_cashier':
                # If it was auto-generated during save (from role change)
                raw_pin = getattr(membership, '_raw_pin_for_display', None)
                if raw_pin:
                    messages.success(
                        request,
                        f"✅ {user.full_name} updated as Cashier. "
                        f"NEW POS PIN: <strong style='font-size: 1.4rem; letter-spacing: 4px; color: #fc5c00;'>{raw_pin}</strong> "
                        f"<br><small>Write this down. It will NOT be shown again.</small>"
                    )
                else:
                    messages.success(
                        request,
                        f"✅ {user.full_name} updated. "
                        f"Their existing POS PIN has been kept."
                    )
            else:
                messages.success(request, f"Successfully updated {user.full_name}.")

            return redirect('accounts:staff-list')
        except Exception as e:
            messages.error(request, f"Error updating staff: {str(e)}")

    branches = Branch.objects.filter(company=company, is_active=True)
    return render(request, 'accounts/staff_form.html', {
        'company': company,
        'membership': membership,
        'staff_user': user,
        'branches': branches,
        'role_choices': allowed_roles,
        'is_edit': True
    })


# ============================================
# STAFF DETAIL
# ============================================

@login_required
def staff_detail(request, membership_id):
    company, _ = get_active_company(request)
    membership = get_object_or_404(Membership, id=membership_id, company=company)

    return render(request, 'accounts/staff_detail.html', {
        'company': company,
        'membership': membership,
        'staff_user': membership.user,
    })


# ============================================
# STAFF DELETE
# ============================================

@login_required
def staff_delete(request, membership_id):
    company, _ = get_active_company(request)
    membership = get_object_or_404(Membership, id=membership_id, company=company)

    if membership.user == request.user:
        messages.error(request, "You cannot remove yourself from the company.")
        return redirect('accounts:staff-list')

    if request.method == 'POST':
        user_name = membership.user.full_name
        membership.is_active = False
        membership.save()
        messages.success(request, f"{user_name} has been removed from {company.name}.")
        return redirect('accounts:staff-list')

    return render(request, 'accounts/staff_confirm_delete.html', {
        'company': company,
        'membership': membership,
    })


# ============================================
# STAFF TOGGLE STATUS
# ============================================

@login_required
def staff_toggle_status(request, membership_id):
    company, _ = get_active_company(request)
    membership = get_object_or_404(Membership, id=membership_id, company=company)

    if membership.user == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect('accounts:staff-list')

    if request.method == 'POST':
        membership.is_active = not membership.is_active
        membership.save()

        status_text = "activated" if membership.is_active else "deactivated"
        messages.success(request, f"{membership.user.full_name} has been {status_text}.")

    return redirect('accounts:staff-list')


# ============================================
# STAFF RESET POS PIN (Admin Only)
# ============================================

@login_required
def staff_reset_pin(request, membership_id):
    """
    Reset a cashier's POS PIN. Generates a new unique PIN and displays it once.
    """
    company, _ = get_active_company(request)
    membership = get_object_or_404(Membership, id=membership_id, company=company)

    if membership.role != 'company_cashier':
        messages.error(request, "Only cashiers have a POS PIN.")
        return redirect('accounts:staff-list')

    if request.method != 'POST':
        return redirect('accounts:staff-list')

    # Clear existing PIN and regenerate
    membership.pos_pin = None
    membership.save()  # save() auto-generates a new PIN

    raw_pin = getattr(membership, '_raw_pin_for_display', None)
    if raw_pin:
        messages.success(
            request,
            f"🔑 POS PIN for {membership.user.full_name} has been reset. "
            f"NEW PIN: <strong style='font-size: 1.4rem; letter-spacing: 4px; color: #fc5c00;'>{raw_pin}</strong> "
            f"<br><small>Give this to the cashier. The old PIN no longer works.</small>"
        )
    else:
        messages.error(request, "Failed to regenerate PIN. Please try again.")

    return redirect('accounts:staff-list')