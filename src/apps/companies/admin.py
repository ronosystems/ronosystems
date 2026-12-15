from django.contrib import admin
from django.utils.html import format_html
from django.urls import reverse
from django.utils import timezone

from .models import (
    BusinessType,
    CompanyApplication,
    Company,
    CompanyJoinRequest,
    SupportSession,
    TenantFeedback,
    ContactMessage,
    Gallery,
    Branch,
    Expense,
)


# ============================================
# BUSINESS TYPE
# ============================================

@admin.register(BusinessType)
class BusinessTypeAdmin(admin.ModelAdmin):
    list_display = ('name', 'icon', 'is_active', 'created_at', 'updated_at')
    search_fields = ('name', 'description')
    list_filter = ('is_active',)
    readonly_fields = ('created_at', 'updated_at')
    ordering = ('name',)


# ============================================
# COMPANY APPLICATIONS
# ============================================

@admin.register(CompanyApplication)
class CompanyApplicationAdmin(admin.ModelAdmin):
    list_display = (
        'company_name', 'admin_email', 'admin_phone',
        'status', 'created_at',
    )
    list_filter = ('status', 'created_at')
    search_fields = (
        'company_name', 'company_email', 'company_phone',
        'admin_email', 'admin_phone', 'admin_first_name', 'admin_last_name',
    )
    readonly_fields = ('created_at', 'password_hash')
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 25

    fieldsets = (
        ('Company', {
            'fields': (
                'company_name', 'company_pin', 'company_email',
                'company_phone', 'company_website',
            ),
        }),
        ('Address', {
            'fields': ('address', 'city', 'state', 'country', 'postal_code'),
        }),
        ('Admin User', {
            'fields': (
                'admin_first_name', 'admin_last_name', 'admin_email',
                'admin_phone', 'admin_id_number',
            ),
        }),
        ('Application', {
            'fields': ('status', 'password_hash', 'created_at'),
        }),
    )

    actions = ['mark_approved', 'mark_rejected', 'mark_pending']

    @admin.action(description='Mark selected applications as approved')
    def mark_approved(self, request, queryset):
        updated = queryset.update(status='approved')
        self.message_user(request, f"{updated} application(s) approved.")

    @admin.action(description='Mark selected applications as rejected')
    def mark_rejected(self, request, queryset):
        updated = queryset.update(status='rejected')
        self.message_user(request, f"{updated} application(s) rejected.")

    @admin.action(description='Mark selected applications as pending')
    def mark_pending(self, request, queryset):
        updated = queryset.update(status='pending')
        self.message_user(request, f"{updated} application(s) set to pending.")


# ============================================
# COMPANY
# ============================================

@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'company_id', 'business_type',
        'subdomain', 'custom_domain', 'domain_verified',
        'status', 'is_active', 'plan',
    )
    list_filter = (
        'status', 'is_active', 'domain_verified',
        'business_type', 'plan',
    )
    search_fields = (
        'name', 'company_id', 'subdomain', 'custom_domain',
        'email', 'phone', 'registration_number', 'company_pin',
    )
    readonly_fields = ('company_id', 'created_at', 'updated_at')
    list_per_page = 25

    fieldsets = (
        ('Identity', {
            'fields': (
                'company_id', 'name', 'business_type',
                'registration_number', 'company_pin',
            ),
        }),
        ('Address', {
            'fields': (
                'address', 'city', 'state', 'country', 'postal_code',
            ),
        }),
        ('Contact', {
            'fields': ('email', 'phone', 'website'),
        }),
        ('Branding', {
            'fields': (
                'logo', 'favicon', 'login_background', 'receipt_logo',
                'primary_color', 'secondary_color', 'accent_color',
                'system_name',
            ),
        }),
        ('Hero / About', {
            'classes': ('collapse',),
            'fields': (
                'hero_video', 'hero_image', 'hero_title', 'hero_subtitle',
                'tagline', 'about_tagline', 'about_mission', 'about_vision',
                'about_story', 'years_in_business', 'founded_year',
            ),
        }),
        ('Social Links', {
            'classes': ('collapse',),
            'fields': (
                'facebook_url', 'twitter_url', 'instagram_url',
                'linkedin_url', 'telegram_url', 'whatsapp_number',
            ),
        }),
        ('Custom Domain', {
            'fields': ('subdomain', 'custom_domain', 'domain_verified'),
            'description': (
                'Subdomain is auto-generated from the company name. '
                'Custom domain must be a hostname like "myshop.co.ke" '
                '(no https://, no www, no trailing slash). '
                'Set domain_verified=True after DNS points to your server.'
            ),
        }),
        ('Subscription', {
            'fields': (
                'plan', 'subscription_start', 'subscription_end',
                'status', 'is_active',
            ),
        }),
        ('Metadata', {
            'classes': ('collapse',),
            'fields': ('created_by', 'created_at', 'updated_at'),
        }),
    )

    actions = ['activate_companies', 'deactivate_companies', 'suspend_companies']

    @admin.action(description='Activate selected companies')
    def activate_companies(self, request, queryset):
        updated = queryset.update(status='active', is_active=True)
        self.message_user(request, f"{updated} company(s) activated.")

    @admin.action(description='Deactivate selected companies')
    def deactivate_companies(self, request, queryset):
        updated = queryset.update(status='inactive', is_active=False)
        self.message_user(request, f"{updated} company(s) deactivated.")

    @admin.action(description='Suspend selected companies')
    def suspend_companies(self, request, queryset):
        updated = queryset.update(status='suspended', is_active=False)
        self.message_user(request, f"{updated} company(s) suspended.")


# ============================================
# COMPANY JOIN REQUESTS
# ============================================

@admin.register(CompanyJoinRequest)
class CompanyJoinRequestAdmin(admin.ModelAdmin):
    list_display = (
        'email', 'company', 'full_name',
        'requested_role', 'assigned_role',
        'status', 'created_at',
    )
    list_filter = ('status', 'requested_role', 'company')
    search_fields = (
        'email', 'username', 'first_name', 'last_name', 'phone',
    )
    readonly_fields = (
        'created_at', 'updated_at', 'reviewed_at',
        'password_hash',
    )
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)

    fieldsets = (
        ('Requester', {
            'fields': (
                'company', 'first_name', 'last_name',
                'username', 'email', 'phone',
                'password_hash',
            ),
        }),
        ('Request', {
            'fields': ('requested_role', 'status'),
        }),
        ('Review', {
            'fields': (
                'assigned_role', 'assigned_user', 'assigned_branch',
                'reviewed_by', 'reviewed_at', 'rejection_reason',
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
        }),
    )

    actions = ['approve_requests', 'reject_requests', 'reset_to_pending']

    @admin.action(description='Approve selected join requests')
    def approve_requests(self, request, queryset):
        count = 0
        for jr in queryset:
            jr.mark_approved(
                reviewed_by=request.user,
                assigned_role=jr.requested_role or 'company_staff',
            )
            count += 1
        self.message_user(request, f"{count} request(s) approved.")

    @admin.action(description='Reject selected join requests')
    def reject_requests(self, request, queryset):
        count = 0
        for jr in queryset:
            jr.mark_rejected(reviewed_by=request.user, reason='Rejected via admin')
            count += 1
        self.message_user(request, f"{count} request(s) rejected.")

    @admin.action(description='Reset selected requests to pending')
    def reset_to_pending(self, request, queryset):
        count = 0
        for jr in queryset:
            jr.mark_pending()
            count += 1
        self.message_user(request, f"{count} request(s) reset to pending.")


# ============================================
# SUPPORT SESSIONS
# ============================================

@admin.register(SupportSession)
class SupportSessionAdmin(admin.ModelAdmin):
    list_display = (
        'super_admin', 'company', 'started_at',
        'ended_at', 'is_active',
    )
    list_filter = ('is_active', 'company')
    search_fields = (
        'super_admin__username', 'super_admin__email',
        'company__name', 'reason',
    )
    readonly_fields = (
        'started_at', 'ended_at', 'ip_address', 'user_agent',
    )
    date_hierarchy = 'started_at'
    ordering = ('-started_at',)

    actions = ['end_sessions']

    @admin.action(description='End selected support sessions')
    def end_sessions(self, request, queryset):
        count = 0
        for s in queryset.filter(is_active=True):
            s.end_session()
            count += 1
        self.message_user(request, f"{count} session(s) ended.")


# ============================================
# TENANT FEEDBACK
# ============================================

@admin.register(TenantFeedback)
class TenantFeedbackAdmin(admin.ModelAdmin):
    list_display = (
        'title', 'company', 'feedback_type', 'severity',
        'status', 'submitted_by', 'created_at',
    )
    list_filter = (
        'feedback_type', 'severity', 'status', 'company',
    )
    search_fields = (
        'title', 'message', 'company__name', 'submitted_by__username',
    )
    readonly_fields = (
        'created_at', 'updated_at', 'resolved_at', 'resolved_by',
    )
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 25

    fieldsets = (
        ('Feedback', {
            'fields': (
                'company', 'submitted_by', 'branch',
                'feedback_type', 'severity', 'title', 'message',
            ),
        }),
        ('Context', {
            'fields': (
                'page_url', 'user_agent', 'ip_address',
                'screenshot', 'screenshot_format',
            ),
        }),
        ('Triage', {
            'fields': (
                'status', 'admin_notes',
                'resolved_at', 'resolved_by',
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
        }),
    )

    actions = [
        'mark_reviewing', 'mark_planned', 'mark_in_progress',
        'mark_done', 'mark_wont_fix', 'mark_new',
    ]

    @admin.action(description='Mark selected feedback as reviewing')
    def mark_reviewing(self, request, queryset):
        count = queryset.update(status=TenantFeedback.STATUS_REVIEWING)
        self.message_user(request, f"{count} item(s) set to reviewing.")

    @admin.action(description='Mark selected feedback as planned')
    def mark_planned(self, request, queryset):
        count = queryset.update(status=TenantFeedback.STATUS_PLANNED)
        self.message_user(request, f"{count} item(s) set to planned.")

    @admin.action(description='Mark selected feedback as in progress')
    def mark_in_progress(self, request, queryset):
        count = queryset.update(status=TenantFeedback.STATUS_IN_PROGRESS)
        self.message_user(request, f"{count} item(s) set to in progress.")

    @admin.action(description='Mark selected feedback as done')
    def mark_done(self, request, queryset):
        now = timezone.now()
        count = queryset.update(
            status=TenantFeedback.STATUS_DONE,
            resolved_at=now,
            resolved_by=request.user,
        )
        self.message_user(request, f"{count} item(s) marked done.")

    @admin.action(description="Mark selected feedback as won't fix")
    def mark_wont_fix(self, request, queryset):
        now = timezone.now()
        count = queryset.update(
            status=TenantFeedback.STATUS_WONT_FIX,
            resolved_at=now,
            resolved_by=request.user,
        )
        self.message_user(request, f"{count} item(s) marked won't fix.")

    @admin.action(description='Reset selected feedback to new')
    def mark_new(self, request, queryset):
        count = queryset.update(
            status=TenantFeedback.STATUS_NEW,
            resolved_at=None,
            resolved_by=None,
        )
        self.message_user(request, f"{count} item(s) reset to new.")


# ============================================
# CONTACT MESSAGES
# ============================================

@admin.register(ContactMessage)
class ContactMessageAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'email', 'subject',
        'is_read', 'reply_method', 'replied_at', 'created_at',
    )
    list_filter = ('is_read', 'reply_method', 'created_at')
    search_fields = (
        'name', 'email', 'phone', 'whatsapp_number',
        'subject', 'message',
    )
    readonly_fields = (
        'created_at', 'replied_at', 'get_formatted_phone',
        'get_formatted_whatsapp',
    )
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)

    fieldsets = (
        ('Sender', {
            'fields': (
                'company', 'name', 'email',
                'phone', 'whatsapp_number',
                'get_formatted_phone', 'get_formatted_whatsapp',
            ),
        }),
        ('Message', {
            'fields': ('subject', 'message', 'is_read'),
        }),
        ('Reply', {
            'fields': (
                'admin_reply', 'reply_method', 'replied_at',
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at',),
        }),
    )

    actions = ['mark_read', 'mark_unread']

    @admin.action(description='Mark selected messages as read')
    def mark_read(self, request, queryset):
        count = queryset.update(is_read=True)
        self.message_user(request, f"{count} message(s) marked read.")

    @admin.action(description='Mark selected messages as unread')
    def mark_unread(self, request, queryset):
        count = queryset.update(is_read=False)
        self.message_user(request, f"{count} message(s) marked unread.")


# ============================================
# GALLERY
# ============================================

@admin.register(Gallery)
class GalleryAdmin(admin.ModelAdmin):
    list_display = ('title', 'company', 'is_active', 'created_at', 'preview')
    list_filter = ('is_active', 'company')
    search_fields = ('title', 'description', 'company__name')
    readonly_fields = ('created_at', 'preview')

    fieldsets = (
        ('Image', {
            'fields': ('company', 'title', 'description', 'image', 'preview'),
        }),
        ('Status', {
            'fields': ('is_active', 'created_at'),
        }),
    )

    def preview(self, obj):
        if not obj.image_url:
            return '—'
        return format_html(
            '<img src="{}" style="max-height:80px; border:1px solid #ccc;" />',
            obj.image_url,
        )
    preview.short_description = 'Preview'


# ============================================
# BRANCH
# ============================================

@admin.register(Branch)
class BranchAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'code', 'company',
        'is_mother_branch', 'is_active', 'city', 'phone',
    )
    list_filter = ('is_active', 'is_mother_branch', 'company')
    search_fields = (
        'name', 'code', 'company__name',
        'city', 'phone', 'email',
    )
    readonly_fields = ('created_at', 'updated_at')
    list_select_related = ('company', 'parent', 'manager')

    fieldsets = (
        ('Identity', {
            'fields': (
                'company', 'name', 'code',
                'is_mother_branch', 'parent',
            ),
        }),
        ('Contact', {
            'fields': ('address', 'city', 'country', 'phone', 'email'),
        }),
        ('Management', {
            'fields': ('manager', 'currency', 'currency_symbol', 'is_active'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
        }),
    )


# ============================================
# EXPENSE
# ============================================

@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = (
        'description', 'company', 'expense_type',
        'amount', 'expense_date', 'status',
        'payment_method', 'is_pdf',
    )
    list_filter = (
        'status', 'expense_type', 'payment_method',
        'company', 'expense_date',
    )
    search_fields = (
        'description', 'employee_name', 'employee_id',
        'landlord_name', 'bill_name', 'reference', 'receipt_number',
        'company__name',
    )
    readonly_fields = (
        'created_at', 'updated_at',
        'approved_at', 'paid_at',
        'is_pdf', 'attachment_url',
    )
    date_hierarchy = 'expense_date'
    ordering = ('-expense_date', '-created_at')
    list_select_related = ('company', 'branch', 'created_by')

    fieldsets = (
        ('Expense', {
            'fields': (
                'company', 'branch', 'expense_type', 'expense_date',
                'description', 'amount',
            ),
        }),
        ('Details', {
            'fields': (
                'employee_name', 'employee_id', 'employee_phone', 'salary_month',
                'rent_month', 'landlord_name', 'landlord_phone',
                'bill_type', 'bill_name', 'bill_period',
                'category',
            ),
        }),
        ('Payment', {
            'fields': (
                'payment_method', 'reference', 'receipt_number',
                'attachment', 'attachment_format', 'is_pdf', 'attachment_url',
                'notes',
            ),
        }),
        ('Status', {
            'fields': (
                'status', 'created_by',
                'approved_by', 'approved_at',
                'paid_by', 'paid_at',
                'updated_by',
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
        }),
    )

    actions = ['approve_expenses', 'reject_expenses', 'mark_paid']

    @admin.action(description='Approve selected expenses')
    def approve_expenses(self, request, queryset):
        count = 0
        for e in queryset:
            e.approve(request.user)
            count += 1
        self.message_user(request, f"{count} expense(s) approved.")

    @admin.action(description='Reject selected expenses')
    def reject_expenses(self, request, queryset):
        count = 0
        for e in queryset:
            e.reject()
            count += 1
        self.message_user(request, f"{count} expense(s) rejected.")

    @admin.action(description='Mark selected expenses as paid')
    def mark_paid(self, request, queryset):
        count = 0
        for e in queryset:
            e.mark_paid(request.user)
            count += 1
        self.message_user(request, f"{count} expense(s) marked paid.")