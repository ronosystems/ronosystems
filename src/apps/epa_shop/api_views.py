# apps/epa_shop/api_views.py
"""
API endpoints for offline sync.

Auth: JWT (MembershipJWTAuthentication already configured in settings).
CSRF: exempt — JWT is the auth mechanism, CSRF is redundant here.
"""

import json
from decimal import Decimal
from uuid import UUID

from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.companies.models import Branch

from .models import Sale
from .serializers import SaleSerializer
from .services.sale_service import (
    SaleInput,
    SaleLineInput,
    SaleCreationError,
    create_sale,
    _resolve_product,
)


def _get_request_context(request):
    """
    Resolve company + user + branch for a JWT-authenticated request.
    Falls back gracefully if the middleware set request.company / request.membership.
    """
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return None, None, None, 'Authentication required.'

    # Prefer middleware-set company (MembershipJWTAuthentication)
    company = (
        getattr(request, 'company', None)
        or getattr(getattr(request, 'membership', None), 'company', None)
        or getattr(user, 'company', None)
    )
    if not company:
        return None, None, None, 'No company context. Ensure JWT carries company_id.'

    membership = getattr(request, 'membership', None)
    branch = (
        getattr(membership, 'branch', None)
        or getattr(user, 'branch', None)
    )
    return company, user, branch, None


@csrf_exempt
@require_POST
def sync_sale(request):
    """
    POST /api/epa_shop/sales/sync/

    Accepts a sale that was created offline. Idempotent via client_uuid.

    Request body (JSON):
    {
        "client_uuid": "550e8400-e29b-41d4-a716-446655440000",
        "local_receipt_number": "F000001-OFF-1",
        "sale_date": "2025-06-15T14:30:00+03:00",
        "branch_id": 3,
        "customer_name": "John Doe",
        "customer_phone": "0712345678",
        "customer_email": "",
        "payment_method": "cash",
        "payment_status": "paid",
        "payment_reference": null,
        "items": [
            {
                "product_kind": "smartphone",
                "product_code": "F000001",
                "unit_identifier": "356938035643809",
                "quantity": 1,
                "price": 15000
            }
        ]
    }

    Responses:
      201 CREATED  — new sale created, body = full sale
      200 OK       — sale with this client_uuid already exists, body = existing sale
      400/404      — validation error
      500          — unexpected error
    """
    # --- 1. Auth + context ---
    company, user, default_branch, err = _get_request_context(request)
    if err:
        return JsonResponse({'error': err}, status=401)

    # --- 2. Parse body ---
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    # --- 3. Validate client_uuid ---
    client_uuid_raw = (data.get('client_uuid') or '').strip()
    if not client_uuid_raw:
        return JsonResponse(
            {'error': 'client_uuid is required for offline sync.'}, status=400
        )
    try:
        client_uuid = str(UUID(client_uuid_raw))
    except (ValueError, TypeError):
        return JsonResponse({'error': 'client_uuid must be a valid UUID.'}, status=400)

    # --- 4. Idempotency: if already synced, return existing ---
    existing = Sale.objects.filter(
        client_uuid=client_uuid, company=company
    ).first()
    if existing:
        return JsonResponse({
            'success': True,
            'created': False,
            'sale': SaleSerializer(existing).data,
            'company_sale_id': existing.company_sale_id,
        }, status=200)

    # --- 5. Resolve branch ---
    branch_id = data.get('branch_id')
    branch = None
    if branch_id:
        branch = Branch.objects.filter(id=branch_id, company=company).first()
        if not branch:
            return JsonResponse({'error': f'Branch {branch_id} not found.'}, status=404)
    if not branch:
        branch = default_branch
    if not branch:
        return JsonResponse(
            {'error': 'No branch — provide branch_id or ensure user has a branch.'},
            status=400,
        )

    # --- 6. Parse sale_date (from device clock) ---
    sale_date_raw = data.get('sale_date')
    sale_date = None
    if sale_date_raw:
        sale_date = parse_datetime(sale_date_raw)
        if sale_date and timezone.is_naive(sale_date):
            sale_date = timezone.make_aware(sale_date)
    if not sale_date:
        sale_date = timezone.now()

    # --- 7. Build SaleLineInput list ---
    items = data.get('items') or []
    if not items:
        return JsonResponse({'error': 'At least one item is required.'}, status=400)

    lines = []
    for idx, item in enumerate(items, start=1):
        product_code = (item.get('product_code') or '').strip()
        if not product_code:
            return JsonResponse(
                {'error': f'Row {idx}: product_code is required.'}, status=400
            )

        # Optional: trust product_kind from client, but resolve via DB as fallback.
        # Valid kinds: smartphone, featurephone, electronic, accessory.
        # Legacy 'phone' (from an old offline client) is normalized to 'smartphone';
        # _resolve_product can still return 'featurephone' when appropriate.
        product_kind = (item.get('product_kind') or '').strip().lower()
        if product_kind == 'phone':
            product_kind = 'smartphone'
        if product_kind not in ('smartphone', 'featurephone', 'electronic', 'accessory'):
            product, kind, _sku = _resolve_product(company, product_code)
            if not product:
                return JsonResponse(
                    {'error': f'Row {idx}: product "{product_code}" not found.'},
                    status=404,
                )
            product_kind = kind.lower()

        try:
            qty = int(item.get('quantity', 1) or 1)
            price = Decimal(str(item.get('price', 0) or 0))
        except (ValueError, TypeError, ArithmeticError):
            return JsonResponse(
                {'error': f'Row {idx}: invalid quantity or price.'}, status=400
            )

        lines.append(SaleLineInput(
            product_kind=product_kind,
            product_code=product_code,
            quantity=qty,
            unit_price=price,
            unit_identifier=item.get('unit_identifier') or None,
        ))

    # --- 8. Payment validation ---
    payment_status = (data.get('payment_status') or 'paid').strip().lower()
    if payment_status not in ('paid', 'pending'):
        return JsonResponse(
            {'error': 'payment_status must be "paid" or "pending".'}, status=400
        )
    payment_method = (data.get('payment_method') or 'cash').strip().lower()
    payment_reference = (data.get('payment_reference') or '').strip() or None

    # --- 9. Delegate to create_sale ---
    try:
        sale = create_sale(SaleInput(
            company=company,
            branch=branch,
            user=user,
            customer_name=(data.get('customer_name') or 'Walk-in Customer').strip(),
            customer_phone=(data.get('customer_phone') or '').strip(),
            customer_email=(data.get('customer_email') or '').strip(),
            payment_method=payment_method,
            payment_status=payment_status,
            payment_reference=payment_reference,
            lines=lines,
            client_uuid=client_uuid,
            local_receipt_number=(data.get('local_receipt_number') or '').strip(),
            sale_date=sale_date,
            created_offline=True,
        ))
    except SaleCreationError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)

    # --- 10. Response ---
    return JsonResponse({
        'success': True,
        'created': True,
        'sale': SaleSerializer(sale).data,
        'company_sale_id': sale.company_sale_id,
        'barcode_number': sale.barcode_number,
        'id': sale.id,
    }, status=201)


@csrf_exempt
@require_POST
def sync_order(request):
    """
    POST /api/epa_shop/orders/sync/
    Accepts an order that was created offline.
    """
    # --- 1. Auth + context ---
    company, user, default_branch, err = _get_request_context(request)
    if err:
        return JsonResponse({'error': err}, status=401)

    # --- 2. Parse body ---
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    # --- 3. Validate client_uuid ---
    client_uuid_raw = (data.get('client_uuid') or '').strip()
    if not client_uuid_raw:
        return JsonResponse({'error': 'client_uuid is required.'}, status=400)
    try:
        client_uuid = str(UUID(client_uuid_raw))
    except (ValueError, TypeError):
        return JsonResponse({'error': 'client_uuid must be a valid UUID.'}, status=400)

    # --- 4. Idempotency ---
    # (Assuming you have an Order model or use Sale with a specific flag)
    # For now, we check if this UUID exists in Sale to prevent duplicates
    existing = Sale.objects.filter(client_uuid=client_uuid, company=company).first()
    if existing:
        return JsonResponse({
            'success': True,
            'created': False,
            'company_sale_id': existing.company_sale_id,
        }, status=200)

    # --- 5. Resolve branch ---
    branch_id = data.get('branch_id')
    branch = None
    if branch_id:
        branch = Branch.objects.filter(id=branch_id, company=company).first()
        if not branch:
            return JsonResponse({'error': f'Branch {branch_id} not found.'}, status=404)
    if not branch:
        branch = default_branch
    if not branch:
        return JsonResponse({'error': 'No branch.'}, status=400)

    # --- 6. Parse sale_date ---
    sale_date_raw = data.get('sale_date')
    sale_date = None
    if sale_date_raw:
        sale_date = parse_datetime(sale_date_raw)
        if sale_date and timezone.is_naive(sale_date):
            sale_date = timezone.make_aware(sale_date)
    if not sale_date:
        sale_date = timezone.now()

    # --- 7. Build SaleLineInput list ---
    items = data.get('items') or []
    if not items:
        return JsonResponse({'error': 'At least one item is required.'}, status=400)

    lines = []
    for idx, item in enumerate(items, start=1):
        product_code = (item.get('product_code') or '').strip()
        if not product_code:
            return JsonResponse({'error': f'Row {idx}: product_code is required.'}, status=400)

        product_kind = (item.get('product_kind') or '').strip().lower()
        if product_kind == 'phone':
            product_kind = 'smartphone'
        if product_kind not in ('smartphone', 'featurephone', 'electronic', 'accessory'):
            product, kind, _sku = _resolve_product(company, product_code)
            if not product:
                return JsonResponse({'error': f'Row {idx}: product "{product_code}" not found.'}, status=404)
            product_kind = kind.lower()

        try:
            qty = int(item.get('quantity', 1) or 1)
            price = Decimal(str(item.get('price', 0) or 0))
        except (ValueError, TypeError, ArithmeticError):
            return JsonResponse({'error': f'Row {idx}: invalid quantity or price.'}, status=400)

        lines.append(SaleLineInput(
            product_kind=product_kind,
            product_code=product_code,
            quantity=qty,
            unit_price=price,
            unit_identifier=item.get('unit_identifier') or None,
        ))

    # --- 8. Payment validation ---
    payment_mode = data.get('payment_mode', 'now')
    payment_status = 'paid' if payment_mode == 'now' else 'pending'
    payment_method = (data.get('payment_method') or 'cash').strip().lower()
    payment_reference = (data.get('payment_reference') or '').strip() or None

    # --- 9. Create the order ---
    try:
        # Reusing create_sale for orders (since orders are essentially pending sales)
        sale = create_sale(SaleInput(
            company=company,
            branch=branch,
            user=user,
            customer_name=(data.get('customer_name') or 'Walk-in Customer').strip(),
            customer_phone=(data.get('customer_phone') or '').strip(),
            customer_email=(data.get('customer_email') or '').strip(),
            payment_method=payment_method,
            payment_status=payment_status,
            payment_reference=payment_reference,
            lines=lines,
            client_uuid=client_uuid,
            local_receipt_number=(data.get('local_receipt_number') or '').strip(),
            sale_date=sale_date,
            created_offline=True,
        ))
    except SaleCreationError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)

    return JsonResponse({
        'success': True,
        'created': True,
        'company_sale_id': sale.company_sale_id,
        'id': sale.id,
    }, status=201)