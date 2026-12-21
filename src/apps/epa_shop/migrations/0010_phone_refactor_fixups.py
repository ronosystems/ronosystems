# apps/epa_shop/migrations/0010_phone_refactor_fixups.py
from django.db import migrations, models


# GFK models whose content_type could still be 'phone' (id may vary; looked up at runtime).
GFK_MODELS = [
    'saleitem',
    'stockmovement',
    'productimage',
    'branchstock',
    'purchaseorderitem',
    'warranty',
    'repair',
    'discontinuedproduct',
    'homepagefeaturedproduct',
]


def forwards(apps, schema_editor):
    Unit = apps.get_model('epa_shop', 'Unit')
    Smartphone = apps.get_model('epa_shop', 'Smartphone')
    Electronic = apps.get_model('epa_shop', 'Electronic')
    ContentType = apps.get_model('contenttypes', 'ContentType')

    phone_ct = ContentType.objects.filter(app_label='epa_shop', model='phone').first()
    smartphone_ct = ContentType.objects.filter(app_label='epa_shop', model='smartphone').first()

    # ---------- 1. Backfill Unit.company_id for electronic units ----------
    if phone_ct is None and smartphone_ct is None:
        raise RuntimeError(
            "Neither phone nor smartphone ContentType found — check contenttypes table."
        )

    electronic_ids = list(Unit.objects.filter(
        company__isnull=True, electronic_id__isnull=False
    ).values_list('electronic_id', flat=True).distinct())
    # map electronic_id -> company_id in one query
    electronic_companies = dict(
        Electronic.objects.filter(id__in=electronic_ids)
        .values_list('id', 'company_id')
    )
    for unit in Unit.objects.filter(company__isnull=True, electronic_id__isnull=False):
        cid = electronic_companies.get(unit.electronic_id)
        if cid is not None:
            unit.company_id = cid
            unit.save(update_fields=['company_id'])

    print(f"  backfilled Unit.company_id for electronic units: "
          f"{Unit.objects.filter(company__isnull=False, electronic_id__isnull=False).count()} total electronic units")

    # ---------- 2. Rewrite GFK content_type: phone -> smartphone ----------
    if phone_ct is None or smartphone_ct is None:
        print("  no phone or smartphone ContentType — skipping GFK rewrite")
        return

    phone_ids = list(Smartphone.objects.values_list('id', flat=True))

    for model_name in GFK_MODELS:
        try:
            Model = apps.get_model('epa_shop', model_name)
        except LookupError:
            continue
        if not hasattr(Model, 'content_type_id'):
            continue

        qs = Model.objects.filter(content_type_id=phone_ct.id)
        total = qs.count()
        if total == 0:
            continue
        # Only rewrite those whose object_id actually points at a Smartphone
        to_update = qs.filter(object_id__in=phone_ids)
        upd_count = to_update.count()
        to_update.update(content_type_id=smartphone_ct.id)
        print(f"  {model_name}: {upd_count}/{total} phone rows -> smartphone")

        # Anything left on phone_ct but with object_id not matching any Smartphone
        # is dangling — leave alone (or log it).
        leftover = qs.count()
        if leftover:
            print(f"  {model_name}: WARNING {leftover} rows still on phone ct with non-matching object_id")


def backwards(apps, schema_editor):
    # Don't un-rewrite; the phone rows are deleted and Smartphone is the source of truth.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0009c_phone_refactor_cleanup'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]