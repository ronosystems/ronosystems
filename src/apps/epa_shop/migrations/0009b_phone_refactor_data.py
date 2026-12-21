# apps/epa_shop/migrations/0009b_phone_refactor_data.py
from django.db import migrations, models


SHARED_FIELDS = [
    'product_code', 'barcode', 'company_id', 'category_id', 'supplier_id', 'owner_id',
    'name', 'brand', 'model', 'imei', 'color',
    'storage_capacity', 'ram', 'screen_size', 'battery_capacity',
    'condition', 'purchase_price', 'selling_price', 'best_price',
    'total_quantity_in_stock', 'image', 'warranty_period_months',
    'warranty_expiry', 'network_type', 'features', 'is_active',
    'created_at', 'updated_at',
]

# Models whose GenericForeignKey could be pointing at Phone.
GFK_MODELS = [
    'saleitem', 'stockmovement', 'productimage', 'branchstock',
    'purchaseorderitem', 'warranty', 'repair',
    'discontinuedproduct', 'homepagefeaturedproduct',
]


def forwards(apps, schema_editor):
    Phone = apps.get_model('epa_shop', 'Phone')
    Smartphone = apps.get_model('epa_shop', 'Smartphone')
    Unit = apps.get_model('epa_shop', 'Unit')
    SaleItem = apps.get_model('epa_shop', 'SaleItem')
    ReturnItem = apps.get_model('epa_shop', 'ReturnItem')
    PurchaseOrderItem = apps.get_model('epa_shop', 'PurchaseOrderItem')
    ContentType = apps.get_model('contenttypes', 'ContentType')

    phone_ct = ContentType.objects.filter(app_label='epa_shop', model='phone').first()
    smartphone_ct = ContentType.objects.filter(app_label='epa_shop', model='smartphone').first()

    # 1) Copy Phone → Smartphone preserving PKs (all 8 rows → Smartphone).
    for phone in Phone.objects.all():
        data = {f: getattr(phone, f) for f in SHARED_FIELDS if hasattr(phone, f)}
        data['id'] = phone.id
        # Smartphone.memory_card is NOT NULL on the model; use Phone.memory_card if present
        if hasattr(phone, 'memory_card') and phone.memory_card:
            data['memory_card'] = phone.memory_card
        Smartphone.objects.update_or_create(id=phone.id, defaults=data)

    # 2) Unit.phone_id → Unit.smartphone_id
    Unit.objects.filter(phone_id__isnull=False).update(smartphone_id=models.F('phone_id'))

    # 3) Rewrite GFK content_type: phone → smartphone
    phone_ids = list(Phone.objects.values_list('id', flat=True))
    if phone_ct and smartphone_ct and phone_ids:
        for model_name in GFK_MODELS:
            try:
                Model = apps.get_model('epa_shop', model_name)
            except LookupError:
                continue
            if not hasattr(Model, 'content_type_id'):
                continue
            Model.objects.filter(
                content_type_id=phone_ct.id,
                object_id__in=phone_ids,
            ).update(content_type_id=smartphone_ct.id)

    # 4) Backfill the 4 new company FKs from parents.
    #    SQLite doesn't allow joined field refs in .update(), so resolve
    #    the parent company_id via a subquery per row.
    from django.db.models import Subquery, OuterRef

    # PurchaseOrderItem ← PurchaseOrder.company_id
    PurchaseOrderItem.objects.filter(company__isnull=True).update(
        company_id=Subquery(
            PurchaseOrderItem.objects.filter(pk=OuterRef('pk'))
            .values('purchase_order__company_id')[:1]
        )
    )

    # SaleItem ← Sale.company_id
    SaleItem.objects.filter(company__isnull=True).update(
        company_id=Subquery(
            SaleItem.objects.filter(pk=OuterRef('pk'))
            .values('sale__company_id')[:1]
        )
    )

    # ReturnItem ← Sale.company_id
    ReturnItem.objects.filter(company__isnull=True).update(
        company_id=Subquery(
            ReturnItem.objects.filter(pk=OuterRef('pk'))
            .values('sale__company_id')[:1]
        )
    )

    # Unit ← Smartphone.company_id (for units now pointing at a smartphone)
    Unit.objects.filter(
        company__isnull=True, smartphone_id__isnull=False
    ).update(
        company_id=Subquery(
            Unit.objects.filter(pk=OuterRef('pk'))
            .values('smartphone__company_id')[:1]
        )
    )


def backwards(apps, schema_editor):
    # Deleting Smartphone/FeaturePhone data on rollback is destructive;
    # restore from backup instead.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0009a_phone_refactor_schema'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]