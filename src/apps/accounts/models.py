# apps/accounts/models.py

import secrets
from django.contrib.auth.models import AbstractUser
from django.contrib.auth.hashers import make_password, check_password
from django.db import models
from django.conf import settings as django_settings
from django.conf import settings
import random
import string
import hashlib

def _pin_lookup(company_id, pin):
    digits = ''.join(ch for ch in str(pin or '') if ch.isdigit())
    return hashlib.sha256(f"{company_id}:{digits}".encode()).hexdigest()

class User(AbstractUser):
    ROLE_CHOICES = (
        # Platform / System Roles
        ('guest', 'Guest'),
        ('super_admin', 'Super Admin'),
        ('site_manager', 'Site Manager'),

        # Business Roles (EPA Shop, Kuku, etc.)
        ('company_admin', 'Company Admin'),
        ('company_manager', 'Company Manager'),
        ('company_cashier', 'Company Cashier'),
        ('stock_controller', 'Stock Controller'),
        ('company_agent', 'Company Agent'),
        ('mpesa_agent', 'Mpesa Agent'),
        ('company_technician', 'Company Technician'),
        ('customer_care', 'Customer Care'),
        ('company_staff', 'Company Staff'),

        # Chama Specific Roles
        ('chairperson', 'Chairperson'),
        ('vice_chairperson', 'Vice Chairperson'),
        ('secretary', 'Secretary'),
        ('vice_secretary', 'Vice Secretary'),
        ('treasurer', 'Treasurer'),
        ('loan_officer', 'Loan Officer'),
        ('coopted_member', 'Co-opted Member'),
        ('member', 'Member'),
    )

    email = models.EmailField(unique=True, blank=False)
    username = models.CharField(max_length=150, unique=True, blank=True)

    role = models.CharField(max_length=30, choices=ROLE_CHOICES, default='company_staff')
    company = models.ForeignKey(
        'companies.Company', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='users',
    )
    branch = models.ForeignKey(
        'companies.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='staff',
    )

    # ✅ ADD THIS FIELD:
    dashboard_pin = models.CharField(max_length=128, blank=True, null=True)


    # Contact
    phone = models.CharField(max_length=20, blank=True)
    is_verified = models.BooleanField(default=False)
    two_factor_enabled = models.BooleanField(default=False)

    # Employee details
    staff_id = models.CharField(max_length=50, blank=True)
    department = models.CharField(max_length=100, blank=True)
    position = models.CharField(max_length=100, blank=True)
    hire_date = models.DateField(null=True, blank=True)

    # Profile
    profile_picture = models.ImageField(upload_to='profiles/', blank=True, null=True)
    address = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.username:
            self.username = self.email.split('@')[0]
            while User.objects.filter(username=self.username).exclude(pk=self.pk).exists():
                self.username += str(random.randint(1, 9999))

        if self.is_superuser and self.role != 'super_admin':
            self.role = 'super_admin'
        if self.company_id and self.role == 'guest':
            self.role = 'company_staff'

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.email} ({self.role})"

    # ============================================================
    # MEMBERSHIP HELPERS
    # ============================================================
    def get_companies(self):
        return [
            m.company
            for m in self.memberships.select_related('company').filter(is_active=True)
        ]

    def get_primary_membership(self):
        return self.memberships.filter(
            is_primary=True, is_active=True
        ).select_related('company', 'branch').first()

    def get_membership_for_company(self, company):
        return self.memberships.filter(
            company=company, is_active=True
        ).select_related('company', 'branch').first()

    def has_membership_in(self, company):
        return self.memberships.filter(company=company, is_active=True).exists()


    # ✅ ADD THESE METHODS:
    def set_dashboard_pin(self, raw_pin):
        self.dashboard_pin = make_password(raw_pin)
        self.save()

    def check_dashboard_pin(self, raw_pin):
        if not self.dashboard_pin:
            return False
        return check_password(raw_pin, self.dashboard_pin)

    # ============================================================
    # ROLE HELPERS
    # ============================================================
    @property
    def is_guest(self): return self.role == 'guest'
    @property
    def is_super_admin(self): return self.role == 'super_admin'
    @property
    def is_site_manager(self): return self.role == 'site_manager'
    @property
    def is_company_admin(self): return self.role == 'company_admin'
    @property
    def is_company_manager(self): return self.role == 'company_manager'
    @property
    def is_company_cashier(self): return self.role == 'company_cashier'
    @property
    def is_stock_controller(self): return self.role == 'stock_controller'
    @property
    def is_company_agent(self): return self.role == 'company_agent'
    @property
    def is_mpesa_agent(self): return self.role == 'mpesa_agent'
    @property
    def is_company_technician(self): return self.role == 'company_technician'
    @property
    def is_customer_care(self): return self.role == 'customer_care'
    @property
    def is_company_staff(self): return self.role == 'company_staff'
    @property
    def is_admin_or_manager(self):
        return self.role in ['super_admin', 'company_admin', 'company_manager']

    # Chama roles
    @property
    def is_chairperson(self): return self.role == 'chairperson'
    @property
    def is_vice_chairperson(self): return self.role == 'vice_chairperson'
    @property
    def is_secretary(self): return self.role == 'secretary'
    @property
    def is_vice_secretary(self): return self.role == 'vice_secretary'
    @property
    def is_treasurer(self): return self.role == 'treasurer'
    @property
    def is_loan_officer(self): return self.role == 'loan_officer'
    @property
    def is_coopted_member(self): return self.role == 'coopted_member'
    @property
    def is_member(self): return self.role == 'member'
    @property
    def is_chama_role(self):
        return self.role in {
            'chairperson', 'vice_chairperson',
            'secretary', 'vice_secretary',
            'treasurer', 'loan_officer',
            'coopted_member', 'member',
        }

    @property
    def role_flags(self):
        return {
            'is_super_admin': self.is_super_admin,
            'is_site_manager': self.is_site_manager,
            'is_company_admin': self.is_company_admin,
            'is_company_manager': self.is_company_manager,
            'is_company_cashier': self.is_company_cashier,
            'is_company_agent': self.is_company_agent,
            'is_company_staff': self.is_company_staff,
            'is_stock_controller': self.is_stock_controller,
            'is_mpesa_agent': self.is_mpesa_agent,
            'is_company_technician': self.is_company_technician,
            'is_customer_care': self.is_customer_care,
            'is_guest': self.is_guest,
            'is_chairperson': self.is_chairperson,
            'is_vice_chairperson': self.is_vice_chairperson,
            'is_secretary': self.is_secretary,
            'is_vice_secretary': self.is_vice_secretary,
            'is_treasurer': self.is_treasurer,
            'is_loan_officer': self.is_loan_officer,
            'is_coopted_member': self.is_coopted_member,
            'is_member': self.is_member,
            'is_chama_role': self.is_chama_role,
        }

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or self.username

    @property
    def branch_name(self):
        return self.branch.name if self.branch else 'Not Assigned'

    @property
    def profile_picture_url(self):
        if not self.profile_picture:
            return None

        key = getattr(self.profile_picture, 'name', None) or str(self.profile_picture)
        key = key.strip().lstrip('/')

        if not key:
            return None

        if key.startswith('media/'):
            key = key[len('media/'):]

        cfg = getattr(django_settings, 'CLOUDINARY_STORAGE', {})
        cloud_name = cfg.get('CLOUD_NAME', '')

        if cloud_name:
            return f"https://res.cloudinary.com/{cloud_name}/image/upload/{key}"

        media_url = getattr(django_settings, 'MEDIA_URL', '/media/')
        if not media_url.endswith('/'):
            media_url += '/'
        return f"{media_url}{key}"

    class Meta:
        db_table = 'rono_users'
        ordering = ['-created_at']

# ============================================================
# MEMBERSHIP
# ============================================================
class Membership(models.Model):
    ROLE_CHOICES = User.ROLE_CHOICES

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='memberships',
    )
    company = models.ForeignKey(
        'companies.Company', on_delete=models.CASCADE, related_name='memberships',
    )
    branch = models.ForeignKey(
        'companies.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='memberships',
    )

    company_username = models.CharField(
        max_length=50, unique=True, null=True, blank=True,
        help_text="Auto-generated unique username for this specific company."
    )

    # ============================================================
    # POS PIN
    # ============================================================
    pos_pin = models.CharField(
        max_length=128, blank=True, null=True,
        help_text="Hashed 4-digit PIN for POS offline unlock."
    )

    pos_pin_plain = models.CharField(
        max_length=4, blank=True, null=True,
        help_text="Plaintext PIN for admin reveal (less secure)."
    )

    password = models.CharField(
        max_length=128, blank=True,
        help_text="Password for this company-specific login (hashed)."
    )

    role = models.CharField(max_length=30, choices=ROLE_CHOICES, default='company_staff')
    is_active = models.BooleanField(default=True)
    is_primary = models.BooleanField(default=False)

    invited_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='sent_invitations',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Transient field (not saved to DB) - holds raw PIN for display after creation
    _raw_pin_for_display = None

    # Deterministic, indexable lookup for O(1) PIN login
    pos_pin_lookup = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="sha256(company_id:pin) — deterministic, used for fast login lookup."
    )

    class Meta:
        db_table = 'rono_memberships'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'company'],
                name='unique_user_company_membership'
            ),
            # Guarantee one PIN per company
            models.UniqueConstraint(
                fields=['company', 'pos_pin_lookup'],
                name='unique_pin_per_company',
                condition=models.Q(pos_pin_lookup__isnull=False) & ~models.Q(pos_pin_lookup=''),
            ),
        ]

    @classmethod
    def find_by_pin(cls, company, raw_pin):
        """O(1) lookup of the membership that owns this PIN."""
        lookup = _pin_lookup(company.id, raw_pin)
        return cls.objects.select_related('user', 'company', 'branch').filter(
            company=company, pos_pin_lookup=lookup, is_active=True
        ).first()

    def __str__(self):
        return f"{self.company_username} @ {self.company} ({self.role})"

    # ============================================================
    # PASSWORD HELPERS
    # ============================================================
    def set_password(self, raw_password):
        self.password = make_password(raw_password)

    def check_password(self, raw_password):
        if not self.password:
            return False
        return check_password(raw_password, self.password)

    # ============================================================
    # POS PIN HELPERS
    # ============================================================
    def set_pos_pin(self, raw_pin):
        """Hash and set the POS PIN + deterministic lookup for find_by_pin()."""
        digits = ''.join(ch for ch in str(raw_pin or '') if ch.isdigit())
        self.pos_pin = make_password(digits)
        self.pos_pin_plain = digits
        self.pos_pin_lookup = _pin_lookup(self.company_id, digits)

    def check_pos_pin(self, raw_pin):
        """Verify a raw PIN against the stored hash."""
        if not self.pos_pin:
            return False
        return check_password(raw_pin, self.pos_pin)

    def generate_unique_pos_pin(self):
        """Generate a unique 4-digit PIN for this company (via lookup)."""
        for _ in range(200):
            pin = str(secrets.randbelow(9000) + 1000)
            lookup = _pin_lookup(self.company_id, pin)
            if not Membership.objects.filter(company=self.company, pos_pin_lookup=lookup).exists():
                return pin
        raise RuntimeError("Could not generate unique PIN after 200 tries")

    # ============================================================
    # USERNAME GENERATION
    # ============================================================
    def generate_company_username(self):
        first_name = self.user.first_name or 'X'
        last_name = self.user.last_name or 'X'

        f_initial = first_name[0].upper()
        l_initial = last_name[0].upper()
        c_prefix = self.company.name[0].upper() if self.company.name else 'C'

        while True:
            digits = ''.join(random.choices(string.digits, k=6))
            username = f"{c_prefix}{f_initial}{l_initial}{digits}"

            if not User.objects.filter(username=username).exists() and \
               not Membership.objects.filter(company_username=username).exists():
                return username

    # ============================================================
    # SAVE OVERRIDE
    # ============================================================
    def save(self, *args, **kwargs):
        # 1. Auto-generate username
        if not self.company_username:
            self.company_username = self.generate_company_username()

        # 2. Auto-generate POS PIN for cashiers AND company_staff (anyone who needs POS)
        if self.role in ['company_cashier', 'company_staff'] and not self.pos_pin:
            raw_pin = self.generate_unique_pos_pin()
            self.set_pos_pin(raw_pin)
            self._raw_pin_for_display = raw_pin

        # 2b. Self-heal: if plain PIN exists but lookup is missing, rebuild it.
        # This fixes old rows (JANE, JOHN DOE) on next save.
        if self.pos_pin_plain and not self.pos_pin_lookup:
            self.pos_pin_lookup = _pin_lookup(self.company_id, self.pos_pin_plain)

        # 2c. If lookup exists but plain is missing, keep lookup as-is.
        # Do not clear lookup here.

        # 3. Unset other primary memberships
        if self.is_primary and self.is_active:
            Membership.objects.filter(
                user=self.user, is_primary=True
            ).exclude(pk=self.pk).update(is_primary=False)

        super().save(*args, **kwargs)

        # 4. Sync User model
        if self.is_primary and self.is_active:
            User.objects.filter(pk=self.user_id).update(
                company_id=self.company_id,
                role=self.role,
                branch_id=self.branch_id,
            )





class WebAuthnCredential(models.Model):
    """One row per fingerprint/passkey a user has enrolled."""
    user = models.ForeignKey(
        'accounts.User',   # ← string form — Django resolves this lazily
        on_delete=models.CASCADE,
        related_name='webauthn_credentials',
    )
    credential_id   = models.CharField(max_length=500, unique=True)
    public_key      = models.TextField()
    sign_count      = models.PositiveBigIntegerField(default=0)
    transports      = models.CharField(max_length=100, blank=True)
    label           = models.CharField(max_length=100, blank=True, default='This device')
    rp_id           = models.CharField(max_length=255, blank=True, default='', db_index=True) 
    created_at      = models.DateTimeField(auto_now_add=True)
    last_used_at    = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'accounts_webauthn_credentials'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} — {self.label} ({self.rp_id or 'old'}) ({self.credential_id[:12]}…)"


        