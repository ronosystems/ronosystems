# apps/epa_shop/migrations/0014_repoint_phone_contenttype.py
from django.db import migrations


def forwards(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Smartphone = apps.get_model('epa_shop', 'Smartphone')
    FeaturePhone = apps.get_model('epa_shop', 'FeaturePhone')
    Electronic = apps.get_model('epa_shop', 'Electronic')
    Accessory = apps.get_model('epa_shop', 'Accessory')

    phone_ct = ContentType.objects.filter(app_label='epa_shop', model='phone').first()
    smart_ct = ContentType.objects.filter(app_label='epa_shop', model='smartphone').first()
    if not phone_ct or not smart_ct:
        return

    smart_ids = set(Smartphone.objects.values_list('id', flat=True))

    GFK_MODELS = [
        'ProductImage', 'BranchStock', 'DiscontinuedProduct',
        'Unit', 'SaleItem', 'StockMovement',
        'HomepageFeaturedProduct',
    ]
    for model_name in GFK_MODELS:
        try:
            Model = apps.get_model('epa_shop', model_name)
        except LookupError:
            continue
        if not hasattr(Model, 'content_type_id'):
            continue

        qs = Model.objects.filter(content_type_id=phone_ct.id)

        # Re-point rows whose object_id matches an existing Smartphone
        to_update = qs.filter(object_id__in=smart_ids)
        n = to_update.count()
        if n:
            to_update.update(content_type_id=smart_ct.id)
            print(f'  {model_name}: {n} rows phone → smartphone')

        # Delete orphans (object_id doesn't match anything)
        orphans = qs.exclude(object_id__in=smart_ids)
        orphan_count = orphans.count()
        if orphan_count:
            orphans.delete()
            print(f'  {model_name}: {orphan_count} orphan rows deleted')

    # Clean up phone permissions
    try:
        Perm = apps.get_model('auth', 'Permission')
        perms = Perm.objects.filter(content_type_id=phone_ct.id)
        pcount = perms.count()
        if pcount:
            perms.delete()
            print(f'  auth.Permission: {pcount} rows deleted')
    except LookupError:
        pass


def backwards(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ('epa_shop', '0013_remove_stale_unit_phone_index'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]
    operations = [migrations.RunPython(forwards, backwards)]