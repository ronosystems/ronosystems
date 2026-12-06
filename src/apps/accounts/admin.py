from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.db import connection
from django.db.models import ProtectedError
from django.contrib import messages
from django.shortcuts import redirect
from django.contrib.admin.models import LogEntry
from .models import User

@admin.register(User)
class CustomUserAdmin(UserAdmin):
    list_display = ('email', 'username', 'role', 'company', 'is_active', 'is_verified')
    list_filter = ('role', 'is_active', 'is_verified', 'two_factor_enabled')
    search_fields = ('email', 'username', 'phone')
    fieldsets = UserAdmin.fieldsets + (
        ('RonoSystems Custom Fields', {
            'fields': ('role', 'company', 'phone', 'is_verified', 'two_factor_enabled')
        }),
    )

    actions = ['delete_selected_users']

    @admin.action(description="Delete selected users (cleans related data first)")
    def delete_selected_users(self, request, queryset):
        deleted_count = 0
        errors = []
        
        # Disable foreign key checks for SQLite during this process
        cursor = connection.cursor()
        is_sqlite = connection.vendor == 'sqlite'
        
        if is_sqlite:
            cursor.execute('PRAGMA foreign_keys = OFF;')

        try:
            for user in queryset:
                try:
                    # Manually delete Admin Log entries just to be safe
                    LogEntry.objects.filter(user=user).delete()
                    
                    # Now delete the user
                    user.delete()
                    deleted_count += 1
                except ProtectedError:
                    errors.append(f"{user.email}: protected by related data")
                except Exception as e:
                    errors.append(f"{user.email}: {str(e)}")
        finally:
            # Always turn foreign keys back on, even if something crashed
            if is_sqlite:
                cursor.execute('PRAGMA foreign_keys = ON;')

        if deleted_count:
            self.message_user(request, f"Successfully deleted {deleted_count} user(s).", messages.SUCCESS)
        if errors:
            self.message_user(request, "Some users could not be deleted: " + "; ".join(errors), messages.ERROR)

        return redirect(request.get_full_path())