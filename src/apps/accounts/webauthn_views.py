# apps/accounts/webauthn_views.py
"""
WebAuthn (Fingerprint / Touch ID / Windows Hello / Passkey) unlock for the
dashboard lock screen.

Uses the `webauthn` Python package:
    pip install webauthn
"""
import json
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET
from webauthn import (
    generate_registration_options,
    verify_registration_response,
    generate_authentication_options,
    verify_authentication_response,
    options_to_json,
)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    ResidentKeyRequirement,
    UserVerificationRequirement,
    PublicKeyCredentialDescriptor,
)

from .models import WebAuthnCredential


def _get_rp_id(request):
    """Resolve the WebAuthn Relying Party ID from the current tenant host."""
    host = request.get_host().split(':')[0].lower()
    return host


def _get_rp_name(request):
    """Resolve the display name (company name if present, else default)."""
    try:
        company = getattr(request, 'company', None)
        if company and getattr(company, 'display_name', None):
            return company.display_name
        if company and getattr(company, 'name', None):
            return company.name
    except Exception:
        pass
    return getattr(settings, 'WEBAUTHN_RP_NAME', 'RS AFRICA')


def _get_origin(request):
    """Resolve the exact browser origin (protocol + host + port)."""
    scheme = 'https' if request.is_secure() else 'http'
    return f"{scheme}://{request.get_host()}"


# ---------------------------------------------------------------------------
# Registration — bind a fingerprint/passkey to the logged-in user
# ---------------------------------------------------------------------------

@login_required
@require_POST
def webauthn_register_begin(request):
    """Returns creation options for the browser's navigator.credentials.create()."""
    user = request.user
    rp_id = _get_rp_id(request)
    rp_name = _get_rp_name(request)

    existing = WebAuthnCredential.objects.filter(user=user)
    exclude = [
        PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
        for c in existing
    ]

    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=rp_name,
        user_id=str(user.id).encode(),
        user_name=user.username or user.email or f'user-{user.id}',
        user_display_name=user.get_full_name() or user.username,
        exclude_credentials=exclude,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )

    request.session['webauthn_reg_challenge'] = bytes_to_base64url(options.challenge)
    request.session['webauthn_reg_rp_id'] = rp_id
    request.session['webauthn_reg_origin'] = _get_origin(request)
    return JsonResponse({'options': json.loads(options_to_json(options))})


@login_required
@require_POST
def webauthn_register_finish(request):
    """Verifies the browser's attestation response and stores the credential."""
    try:
        payload = json.loads(request.body)
        cred = payload.get('credential')
        if not cred:
            return JsonResponse({'success': False, 'error': 'Missing credential'}, status=400)

        challenge_b64 = request.session.pop('webauthn_reg_challenge', None)
        if not challenge_b64:
            return JsonResponse({'success': False, 'error': 'No challenge in session'}, status=400)

        expected_rp_id = request.session.pop('webauthn_reg_rp_id', None) or _get_rp_id(request)
        expected_origin = request.session.pop('webauthn_reg_origin', None) or _get_origin(request)

        verification = verify_registration_response(
            credential=cred,
            expected_challenge=base64url_to_bytes(challenge_b64),
            expected_rp_id=expected_rp_id,
            expected_origin=expected_origin,
        )

        WebAuthnCredential.objects.update_or_create(
            user=request.user,
            credential_id=bytes_to_base64url(verification.credential_id),
            defaults={
                'public_key': bytes_to_base64url(verification.credential_public_key),
                'sign_count': verification.sign_count,
                'transports': ','.join(
                    cred.get('response', {}).get('transports', []) or []
                ),
                'label': payload.get('label', 'This device'),
            },
        )
        return JsonResponse({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


# ---------------------------------------------------------------------------
# Authentication — fingerprint unlock on the lock screen
# ---------------------------------------------------------------------------

@csrf_exempt
@require_POST
def webauthn_login_begin(request):
    """Public — returns authentication options for the current user's credentials."""
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    user = request.user if request.user.is_authenticated else None
    if not user:
        user_id = payload.get('user_id')
        if not user_id:
            return JsonResponse({'success': False, 'error': 'Not authenticated'}, status=401)
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(id=user_id).first()
        if not user:
            return JsonResponse({'success': False, 'error': 'User not found'}, status=404)

    creds = WebAuthnCredential.objects.filter(user=user)
    if not creds.exists():
        return JsonResponse(
            {'success': False, 'error': 'No fingerprint enrolled yet. Unlock with PIN first, then enrol.'},
            status=404,
        )

    allow = [
        PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
        for c in creds
    ]

    rp_id = _get_rp_id(request)
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED,
    )

    request.session['webauthn_login_challenge'] = bytes_to_base64url(options.challenge)
    request.session['webauthn_login_rp_id'] = rp_id
    request.session['webauthn_login_origin'] = _get_origin(request)
    return JsonResponse({'options': json.loads(options_to_json(options))})


@csrf_exempt
@require_POST
def webauthn_login_finish(request):
    """Verifies the browser's assertion and unlocks the dashboard session."""
    try:
        payload = json.loads(request.body or '{}')
        cred = payload.get('credential')
        if not cred:
            return JsonResponse({'success': False, 'error': 'Missing credential'}, status=400)

        challenge_b64 = request.session.pop('webauthn_login_challenge', None)
        if not challenge_b64:
            return JsonResponse({'success': False, 'error': 'No challenge in session'}, status=400)

        expected_rp_id = request.session.pop('webauthn_login_rp_id', None) or _get_rp_id(request)
        expected_origin = request.session.pop('webauthn_login_origin', None) or _get_origin(request)

        cred_id = cred.get('id')
        stored = WebAuthnCredential.objects.filter(credential_id=cred_id).first()
        if not stored:
            return JsonResponse({'success': False, 'error': 'Unknown credential'}, status=404)

        verification = verify_authentication_response(
            credential=cred,
            expected_challenge=base64url_to_bytes(challenge_b64),
            expected_rp_id=expected_rp_id,
            expected_origin=expected_origin,
            credential_public_key=base64url_to_bytes(stored.public_key),
            credential_current_sign_count=stored.sign_count,
        )

        stored.sign_count = verification.new_sign_count
        stored.save(update_fields=['sign_count'])

        request.session['dashboard_unlocked'] = True
        request.session['just_unlocked'] = True          # ← ensure entry-lock is skipped on reload
        request.session.modified = True
        request.session.save()

        return JsonResponse({'success': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
@require_GET
def webauthn_status(request):
    """Tells the lock screen whether to show 'Unlock' or 'Enrol'."""
    has_creds = WebAuthnCredential.objects.filter(user=request.user).exists()
    is_unlocked = bool(request.session.get('dashboard_unlocked'))
    return JsonResponse({
        'has_credentials': has_creds,
        'is_unlocked': is_unlocked,
    })


@login_required
@require_POST
def webauthn_remove(request):
    WebAuthnCredential.objects.filter(user=request.user).delete()
    return JsonResponse({'success': True})