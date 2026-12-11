from django.db import migrations
from django.db.models import F


def backfill(apps, schema_editor):
    Unit = apps.get_model('epa_shop', 'Unit')
    
    # We bypass get_for_model() because migrations use historical models
    # which confuses the ContentType manager.
    ContentType = apps.get_model('contenttypes', 'ContentType')
    
    phone_ct = ContentType.objects.filter(app_label='epa_shop', model='phone').first()
    elec_ct = ContentType.objects.filter(app_label='epa_shop', model='electronic').first()

    if phone_ct:
        # 1. Phone-linked units missing content_type
        (
            Unit.objects
            .filter(phone__isnull=False, content_type__isnull=True)
            .update(content_type=phone_ct)
        )
        # 2. Phone-linked units missing object_id
        (
            Unit.objects
            .filter(phone__isnull=False, content_type=phone_ct, object_id__isnull=True)
            .update(object_id=F('phone_id'))
        )

    if elec_ct:
        # 3. Electronic-linked units missing content_type
        (
            Unit.objects
            .filter(electronic__isnull=False, content_type__isnull=True)
            .update(content_type=elec_ct)
        )
        # 4. Electronic-linked units missing object_id
        (
            Unit.objects
            .filter(electronic__isnull=False, content_type=elec_ct, object_id__isnull=True)
            .update(object_id=F('electronic_id'))
        )


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0003_sale_cashier_pin_id'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]