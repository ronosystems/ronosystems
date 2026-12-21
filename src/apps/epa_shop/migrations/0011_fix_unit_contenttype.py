# apps/epa_shop/migrations/0011_fix_unit_contenttype.py
from django.db import migrations


def forwards(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Unit = apps.get_model('epa_shop', 'Unit')
    Smartphone = apps.get_model('epa_shop', 'Smartphone')

    phone_ct = ContentType.objects.filter(app_label='epa_shop', model='phone').first()
    smart_ct = ContentType.objects.filter(app_label='epa_shop', model='smartphone').first()

    if phone_ct is None:
        print("  phone ContentType gone — nothing to fix")
        return
    if smart_ct is None:
        print("  WARNING: smartphone ContentType missing — skipping")
        return

    smart_ids = list(Smartphone.objects.values_list('id', flat=True))

    # Rewrite GFK on Unit: phone ct -> smartphone ct, only where object_id matches a Smartphone
    qs = Unit.objects.filter(content_type_id=phone_ct.id)
    total = qs.count()
    to_update = qs.filter(object_id__in=smart_ids)
    n = to_update.count()
    to_update.update(content_type_id=smart_ct.id)
    print(f"  Unit: {n}/{total} phone-ct units -> smartphone ct")

    # Anything left on phone ct (dangling object_id) — null it out rather than
    # letting remove_stale_contenttypes delete the rows.
    leftover = qs.count()
    if leftover:
        print(f"  Unit: clearing {leftover} dangling phone-ct GFK rows (content_type_id=None, object_id=None)")
        qs.update(content_type_id=None, object_id=None)


def backwards(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0010_phone_refactor_fixups'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]