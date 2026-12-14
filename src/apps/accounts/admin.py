from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.db import connection
from django.db.models import ProtectedError
from django.contrib import messages
from django.shortcuts import redirect
from django.contrib.admin.models import LogEntry
from django.utils.html import format_html
from .models import User, Membership


# ============================================================
# MEMBERSHIP INLINE
# ============================================================
class MembershipInline(admin.StackedInline):
    model = Membership
    fk_name = 'user'
    extra = 0
    can_delete = False
    show_change_link = True
    readonly_fields = ('pos_pin', 'pos_pin_plain', 'pos_pin_lookup',
                       'company_username', 'created_at', 'updated_at')
    fields = (
        'company', 'company_username', 'branch', 'role',
        'is_active', 'is_primary',
        'pos_pin', 'pos_pin_plain', 'pos_pin_lookup',
        'invited_by', 'created_at', 'updated_at',
    )


# ============================================================
# USER ADMIN — grouped columns (2 per cell)
# ============================================================
@admin.register(User)
class CustomUserAdmin(UserAdmin):
    # Only 4 columns — each cell packs 2 pieces of info
    list_display = (
        'user_identity',     # email + full_name
        'role_company',      # role + company
        'contact_status',    # phone + active/verified
        'created_info',      # joined + last login
    )
    list_filter = ('role', 'is_active', 'is_verified',
                   'two_factor_enabled', 'company', 'branch')
    search_fields = ('email', 'username', 'first_name', 'last_name',
                     'phone', 'staff_id')
    list_select_related = ('company', 'branch')
    ordering = ('-created_at',)
    list_per_page = 50
    readonly_fields = ('created_at', 'updated_at', 'last_login', 'date_joined')

    fieldsets = (
        ('Login', {'fields': ('email', 'username', 'password')}),
        ('Personal Info', {'fields': ('first_name', 'last_name', 'phone',
                                       'profile_picture', 'address')}),
        ('Role & Assignment', {'fields': ('role', 'company', 'branch',
                                           'is_active', 'is_staff', 'is_superuser')}),
        ('Security', {'fields': ('dashboard_pin', 'is_verified',
                                  'two_factor_enabled',
                                  'groups', 'user_permissions')}),
        ('Employee Details', {'fields': ('staff_id', 'department',
                                         'position', 'hire_date')}),
        ('Timestamps', {'fields': ('last_login', 'date_joined',
                                    'created_at', 'updated_at')}),
    )

    add_fieldsets = (
        ('Create User', {
            'classes': ('wide',),
            'fields': ('email', 'username', 'password1', 'password2',
                       'first_name', 'last_name', 'role', 'company',
                       'branch', 'phone'),
        }),
    )

    inlines = [MembershipInline]
    actions = ['delete_selected_users']

    # ── GROUPED COLUMNS ──
    @admin.display(description='User (Email / Name)', ordering='email')
    def user_identity(self, obj):
        full = obj.full_name or obj.username or ''
        return format_html(
            '<div><strong>{}</strong></div>'
            '<div style="font-size:11px;color:#666;">{}</div>',
            obj.email or '—',
            full,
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
            self.message_user(request,
                              f"Successfully deleted {deleted_count} user(s).",
                              messages.SUCCESS)
        if errors:
            self.message_user(request,
                              "Some users could not be deleted: " + "; ".join(errors),
                              messages.ERROR)

        return redirect(request.get_full_path())


# ============================================================
# MEMBERSHIP ADMIN — grouped columns (2 per cell)
# ============================================================
@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    # 4 columns — each packs 2 values
    list_display = (
        'user_company',      # username + company
        'role_branch',       # role + branch
        'status_pin',        # active/primary + POS PIN
        'created_info',      # date created
    )
    list_filter = ('role', 'is_active', 'is_primary', 'company', 'branch')
    search_fields = ('company_username', 'user__email', 'user__username',
                     'user__first_name', 'user__last_name', 'pos_pin_plain')
    list_select_related = ('user', 'company', 'branch')
    readonly_fields = ('pos_pin', 'pos_pin_lookup', 'created_at', 'updated_at')

    fieldsets = (
        ('Identity', {'fields': ('user', 'company', 'company_username', 'branch')}),
        ('Role & Status', {'fields': ('role', 'is_active', 'is_primary', 'invited_by')}),
        ('POS PIN', {
            'fields': ('pos_pin_plain', 'pos_pin', 'pos_pin_lookup'),
            'description': 'POS PIN is used by cashiers to unlock the terminal.',
        }),
        ('Timestamps', {'fields': ('created_at', 'updated_at')}),
    )
    ordering = ('-created_at',)
    list_per_page = 50

    # ── GROUPED COLUMNS ──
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

    @admin.display(description='Status / POS PIN')
    def status_pin(self, obj):
        active = '✓' if obj.is_active else '✗'
        active_color = '#198754' if obj.is_active else '#dc3545'
        primary = ' ★' if obj.is_primary else ''
        pin = obj.pos_pin_plain or '—'
        return format_html(
            '<div><span style="color:{};">{}</span>{} '
            '<span style="font-size:11px;color:#666;">Active</span></div>'
            '<div style="font-size:11px;">PIN: <strong>{}</strong></div>',
            active_color, active, primary, pin,
        )

    @admin.display(description='Created', ordering='created_at')
    def created_info(self, obj):
        created = obj.created_at.strftime('%d %b %Y') if obj.created_at else '—'
        updated = obj.updated_at.strftime('%d %b %Y') if obj.updated_at else '—'
        return format_html(
            '<div style="font-size:11px;"><strong>Added:</strong> {}</div>'
            '<div style="font-size:11px;color:#666;">Upd: {}</div>',
            created, updated,
        )