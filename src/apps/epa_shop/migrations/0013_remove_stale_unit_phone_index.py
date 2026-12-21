# apps/epa_shop/migrations/0013_remove_stale_unit_phone_index.py
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0012_alter_category_category_type'),
    ]

    operations = [
        # State-only: the physical index was already dropped by 0009c's
        # SQLite table-remake, so no SQL is needed. This just clears the
        # phantom index from Django's migration state.
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RemoveIndex(
                    model_name='unit',
                    name='epa_units_phone_i_5d3406_idx',
                ),
            ],
        ),
    ]