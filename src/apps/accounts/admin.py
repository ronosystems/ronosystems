# apps/accounts/admin.py

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.hashers import make_password
from django.db import connection
from django.db.models import ProtectedError
from django.shortcuts import redirect
from django.utils.html import format_html

from .models import User, Membership, WebAuthnCredential


# ============================================================
# FORMS
# ============================================================
class UserAdminForm(UserChangeForm):
    """
    Inherits from UserChangeForm so the `password` field uses Django's
    readonly password hash widget with the 'this form' reset link.
    Also exposes direct password reset inputs.
    """
    password = None  # hide raw hash input; UserChangeForm renders readonly hash + link

    new_password1 = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="New Password",
        help_text="Leave blank to keep existing password.",
    )
    new_password2 = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="Confirm New Password",
        help_text="Enter the same password again to confirm.",
    )

    dashboard_pin_raw = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="Set Dashboard PIN",
        help_text="4-digit PIN. Leave blank to keep existing.",
    )
    clear_dashboard_pin = forms.BooleanField(
        required=False,
        label="Clear Dashboard PIN",
        help_text="Removes the PIN so the user can set a new one.",
    )

    class Meta:
        model = User
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'dashboard_pin' in self.fields:
            self.fields['dashboard_pin'].widget = forms.HiddenInput()
            self.fields['dashboard_pin'].required = False

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get('new_password1')
        p2 = cleaned.get('new_password2')
        if p1 or p2:
            if p1 != p2:
                self.add_error('new_password2', "Passwords do not match.")
            elif len(p1) < 8:
                self.add_error('new_password1', "Password must be at least 8 characters.")
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)

        # Password reset
        new_pw = self.cleaned_data.get('new_password1')
        if new_pw:
            user.set_password(new_pw)

        # Dashboard PIN
        raw_pin = (self.cleaned_data.get('dashboard_pin_raw') or '').strip()
        clear = self.cleaned_data.get('clear_dashboard_pin')

        if clear:
            user.dashboard_pin = None
            user.dashboard_pin_plain = None
        elif raw_pin:
            digits = ''.join(ch for ch in raw_pin if ch.isdigit())
            user.dashboard_pin = make_password(digits)
            user.dashboard_pin_plain = digits

        if commit:
            user.save()
        return user


class MembershipAdminForm(forms.ModelForm):
    dashboard_pin_raw = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="Set Dashboard PIN",
        help_text="4-digit PIN. Leave blank to keep existing.",
    )
    clear_dashboard_pin = forms.BooleanField(
        required=False,
        label="Clear Dashboard PIN",
        help_text="Removes the PIN so the user can set a new one.",
    )

    class Meta:
        model = Membership
        fields = '__all__'

    def save(self, commit=True):
        membership = super().save(commit=False)
        raw_pin = (self.cleaned_data.get('dashboard_pin_raw') or '').strip()
        clear = self.cleaned_data.get('clear_dashboard_pin')

        if commit:
            if membership.pos_pin_plain:
                digits = ''.join(ch for ch in str(membership.pos_pin_plain) if ch.isdigit())
                membership.pos_pin_plain = digits
                membership.set_pos_pin(digits)

            membership.save()

            if membership.user and (raw_pin or clear):
                u = membership.user
                if clear:
                    u.dashboard_pin = None
                    u.dashboard_pin_plain = None
                elif raw_pin:
                    digits = ''.join(ch for ch in raw_pin if ch.isdigit())
                    u.dashboard_pin = make_password(digits)
                    u.dashboard_pin_plain = digits
                u.save(update_fields=['dashboard_pin', 'dashboard_pin_plain'])
        return membership


# ============================================================
# MEMBERSHIP INLINE — DEFAULT TABULAR TABLE
# ============================================================
class MembershipInline(admin.TabularInline):
    model = Membership
    fk_name = 'user'
    extra = 0
    can_delete = False
    show_change_link = True

    fields = (
        'company', 'company_username', 'branch', 'role',
        'is_active', 'is_primary',
        'pos_pin_plain', 'pos_pin', 'pos_pin_lookup',
        'invited_by', 'created_at', 'updated_at',
    )
    readonly_fields = (
        'pos_pin', 'pos_pin_lookup',
        'company_username', 'created_at', 'updated_at',
    )


# ============================================================
# USER ADMIN
# ============================================================
@admin.register(User)
class CustomUserAdmin(UserAdmin):
    form = UserAdminForm

    list_display = (
        'user_identity',
        'role_company',
        'contact_status',
        'pin_status',
        'owner_badge',
        'created_info',
    )
    list_filter = (
        'role', 'is_active', 'is_verified',
        'two_factor_enabled', 'is_superuser', 'company', 'branch',
    )
    search_fields = (
        'email', 'username', 'first_name', 'last_name',
        'phone', 'staff_id', 'dashboard_pin_plain',
    )
    list_select_related = ('company', 'branch')
    ordering = ('-created_at',)
    list_per_page = 50

    readonly_fields = (
        'created_at', 'updated_at', 'last_login', 'date_joined',
        'dashboard_pin', 'dashboard_pin_plain',
    )

    fieldsets = (
        ('Login & Identity', {
            'fields': (
                ('email', 'username'),
                'password',
                ('new_password1', 'new_password2'),
            ),
        }),
        ('Personal Info', {
            'fields': (
                ('first_name', 'last_name'),
                ('phone', 'profile_picture'),
                'address',
            ),
        }),
        ('Role & Assignment', {
            'fields': (
                ('role', 'company'),
                ('branch', 'is_active'),
                ('is_staff', 'is_superuser'),
            ),
            'description': (
                "Superusers / super_admins are platform owners and "
                "bypass all POS/Dashboard PIN locks."
            ),
        }),
        ('Security & Dashboard PIN', {
            'fields': (
                ('dashboard_pin_raw', 'dashboard_pin_plain'),
                ('clear_dashboard_pin', 'dashboard_pin'),
                ('is_verified', 'two_factor_enabled'),
            ),
        }),
        ('Employee Details', {
            'fields': (
                ('staff_id', 'department'),
                ('position', 'hire_date'),
            ),
        }),
        ('Permissions', {
            'fields': (
                'groups',
                'user_permissions',
            ),
        }),
        ('Timestamps', {
            'fields': (
                ('last_login', 'date_joined'),
                ('created_at', 'updated_at'),
            ),
        }),
    )

    add_fieldsets = (
        ('Create User', {
            'classes': ('wide',),
            'fields': (
                ('email', 'username'),
                ('password1', 'password2'),
                ('first_name', 'last_name'),
                ('role', 'company'),
                ('branch', 'phone'),
                'dashboard_pin_raw',
            ),
        }),
    )

    inlines = [MembershipInline]
    actions = ['delete_selected_users', 'reset_dashboard_pin']

    # ── GROUPED LIST COLUMNS ──
    @admin.display(description='User (Email / Name)', ordering='email')
    def user_identity(self, obj):
        full = obj.full_name or obj.username or ''
        return format_html(
            '<div><strong>{}</strong></div>'
            '<div style="font-size:11px;color:#666;">{}</div>',
            obj.email or '—', full,
        )

    @admin.display(description='Role & Company', ordering='role')
    def role_company(self, obj):
        role = obj.get_role_display() if hasattr(obj, 'get_role_display') else obj.role
        company = (obj.company.name if obj.company else '—')
        if len(company) > 22:
            company = company[:20] + '…'
        return format_html(
            '<div><strong>{}</strong></div>'
            '<div style="font-size:11px;color:#666;">{}</div>',
            role, company,
        )

    @admin.display(description='Contact / Status')
    def contact_status(self, obj):
        phone = obj.phone or '—'
        active = '✓ Active' if obj.is_active else '✗ Inactive'
        verified = '✓ Verified' if obj.is_verified else '✗ Unverified'
        active_color = '#198754' if obj.is_active else '#dc3545'
        verified_color = '#198754' if obj.is_verified else '#dc3545'
        return format_html(
            '<div>{}</div>'
            '<div style="font-size:11px;">'
            '<span style="color:{};">{}</span> · '
            '<span style="color:{};">{}</span>'
            '</div>',
            phone, active_color, active, verified_color, verified,
        )

    @admin.display(description='Dashboard PIN (Web)')
    def pin_status(self, obj):
        if obj.dashboard_pin_plain:
            return format_html(
                '<span style="color:#198754;font-weight:700;">✓ {}</span>',
                obj.dashboard_pin_plain,
            )
        if obj.dashboard_pin:
            return format_html('<span style="color:#198754;">✓ Set</span>')
        if obj.is_owner:
            return format_html('<span style="color:#0d6efd;font-weight:700;">BYPASS</span>')
        return format_html('<span style="color:#dc3545;">✗</span>')

    @admin.display(description='Owner', boolean=True)
    def owner_badge(self, obj):
        return obj.is_owner

    @admin.display(description='Joined / Last Login', ordering='created_at')
    def created_info(self, obj):
        joined = obj.created_at.strftime('%d %b %Y') if obj.created_at else '—'
        last = (obj.last_login.strftime('%d %b %Y %H:%M')
                if obj.last_login else 'Never')
        return format_html(
            '<div style="font-size:11px;"><strong>Joined:</strong> {}</div>'
            '<div style="font-size:11px;color:#666;">Last: {}</div>',
            joined, last,
        )

    # ── ACTIONS ──
    @admin.action(description="Delete selected users (cleans related data first)")
    def delete_selected_users(self, request, queryset):
        deleted_count = 0
        errors = []

        cursor = connection.cursor()
        is_sqlite = connection.vendor == 'sqlite'
        if is_sqlite:
            cursor.execute('PRAGMA foreign_keys = OFF;')

        try:
            for user in queryset:
                try:
                    LogEntry.objects.filter(user=user).delete()
                    user.delete()
                    deleted_count += 1
                except ProtectedError:
                    errors.append(f"{user.email}: protected by related data")
                except Exception as e:
                    errors.append(f"{user.email}: {str(e)}")
        finally:
            if is_sqlite:
                cursor.execute('PRAGMA foreign_keys = ON;')

        if deleted_count:
            self.message_user(
                request,
                f"Successfully deleted {deleted_count} user(s).",
                messages.SUCCESS,
            )
        if errors:
            self.message_user(
                request,
                "Some users could not be deleted: " + "; ".join(errors),
                messages.ERROR,
            )

        return redirect(request.get_full_path())

    @admin.action(description="Clear Dashboard PIN for selected users")
    def reset_dashboard_pin(self, request, queryset):
        cleared = 0
        for user in queryset:
            if user.dashboard_pin or user.dashboard_pin_plain:
                user.dashboard_pin = None
                user.dashboard_pin_plain = None
                user.save(update_fields=['dashboard_pin', 'dashboard_pin_plain'])
                cleared += 1
        self.message_user(
            request,
            f"Cleared Dashboard PIN for {cleared} user(s).",
            messages.SUCCESS,
        )


# ============================================================
# MEMBERSHIP ADMIN
# ============================================================
@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    form = MembershipAdminForm

    list_display = (
        'user_company',
        'role_branch',
        'status_pos_pin',
        'dashboard_pin_status',
        'owner_access',
        'created_info',
    )
    list_filter = ('role', 'is_active', 'is_primary', 'company', 'branch')
    search_fields = (
        'company_username', 'user__email', 'user__username',
        'user__first_name', 'user__last_name', 'pos_pin_plain',
        'user__dashboard_pin_plain',
    )
    list_select_related = ('user', 'company', 'branch')
    readonly_fields = (
        'pos_pin', 'pos_pin_lookup',
        'user_dashboard_pin_display',
        'created_at', 'updated_at',
    )

    fieldsets = (
        ('Identity & Role', {
            'fields': (
                ('user', 'company'),
                ('company_username', 'branch'),
                ('role', 'is_active'),
                ('is_primary', 'invited_by'),
            ),
        }),
        ('POS PIN (Terminal)', {
            'fields': (
                'pos_pin_plain',
                'pos_pin',
                'pos_pin_lookup',
            ),
            'description': 'POS PIN (Terminal unlock). Editing pos_pin_plain auto-rehashes and rebuilds lookup.',
        }),
        ('Dashboard PIN (Web)', {
            'fields': (
                'user_dashboard_pin_display',
                'dashboard_pin_raw',
                'clear_dashboard_pin',
            ),
            'description': 'Web Dashboard PIN. Leave Set blank to keep existing, or tick Clear.',
        }),
        ('Timestamps', {
            'fields': (
                ('created_at', 'updated_at'),
            ),
        }),
    )

    ordering = ('-created_at',)
    list_per_page = 50

    def save_model(self, request, obj, form, change):
        if obj.pos_pin_plain:
            digits = ''.join(ch for ch in str(obj.pos_pin_plain) if ch.isdigit())
            obj.pos_pin_plain = digits
            obj.set_pos_pin(digits)
        super().save_model(request, obj, form, change)

    # ── GROUPED LIST COLUMNS ──
    @admin.display(description='User / Company')
    def user_company(self, obj):
        uname = obj.company_username or '—'
        user = obj.user.email if obj.user else '—'
        company = obj.company.name if obj.company else '—'
        if len(company) > 22:
            company = company[:20] + '…'
        return format_html(
            '<div><strong>{}</strong></div>'
            '<div style="font-size:11px;color:#666;">{} · {}</div>',
            uname, user, company,
        )

    @admin.display(description='Role / Branch', ordering='role')
    def role_branch(self, obj):
        role = obj.get_role_display() if hasattr(obj, 'get_role_display') else obj.role
        branch = obj.branch.name if obj.branch else '—'
        if len(branch) > 20:
            branch = branch[:18] + '…'
        return format_html(
            '<div><strong>{}</strong></div>'
            '<div style="font-size:11px;color:#666;">{}</div>',
            role, branch,
        )

    @admin.display(description='Status / POS PIN (Terminal)')
    def status_pos_pin(self, obj):
        active = '✓' if obj.is_active else '✗'
        active_color = '#198754' if obj.is_active else '#dc3545'
        primary = ' ★' if obj.is_primary else ''
        pin = obj.pos_pin_plain or '—'
        return format_html(
            '<div><span style="color:{};">{}</span>{} '
            '<span style="font-size:11px;color:#666;">Active</span></div>'
            '<div style="font-size:11px;">POS PIN: <strong>{}</strong></div>',
            active_color, active, primary, pin,
        )

    @admin.display(description='Dashboard PIN (Web)')
    def dashboard_pin_status(self, obj):
        if not obj.user:
            return format_html('<span style="color:#dc3545;">✗</span>')
        if obj.user.dashboard_pin_plain:
            return format_html(
                '<div style="font-size:11px;">PIN: <strong>{}</strong></div>',
                obj.user.dashboard_pin_plain,
            )
        if obj.user.dashboard_pin:
            return format_html('<div style="font-size:11px;">PIN: <strong>Set</strong></div>')
        if obj.user.is_owner:
            return format_html('<span style="color:#0d6efd;font-weight:700;">BYPASS</span>')
        return format_html('<span style="color:#dc3545;">✗</span>')

    @admin.display(description='Owner Access', boolean=True)
    def owner_access(self, obj):
        return bool(obj.user and obj.user.is_owner)

    @admin.display(description='Current Dashboard PIN')
    def user_dashboard_pin_display(self, obj):
        if not obj.user:
            return '—'
        if obj.user.dashboard_pin_plain:
            return obj.user.dashboard_pin_plain
        if obj.user.dashboard_pin:
            return 'Set (hash only)'
        if obj.user.is_owner:
            return 'BYPASS (owner)'
        return 'Not set'

    @admin.display(description='Created', ordering='created_at')
    def created_info(self, obj):
        created = obj.created_at.strftime('%d %b %Y') if obj.created_at else '—'
        updated = obj.updated_at.strftime('%d %b %Y') if obj.updated_at else '—'
        return format_html(
            '<div style="font-size:11px;"><strong>Added:</strong> {}</div>'
            '<div style="font-size:11px;color:#666;">Upd: {}</div>',
            created, updated,
        )


# ============================================================
# WEBAUTHN CREDENTIAL ADMIN
# ============================================================
@admin.register(WebAuthnCredential)
class WebAuthnCredentialAdmin(admin.ModelAdmin):
    list_display = ('user', 'label', 'rp_id', 'sign_count', 'created_at', 'last_used_at')
    search_fields = ('user__email', 'user__username', 'label', 'credential_id', 'rp_id')
    list_filter = ('rp_id',)
    readonly_fields = ('created_at', 'last_used_at')
    ordering = ('-created_at',)