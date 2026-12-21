# apps/epa_shop/migrations/0009c_phone_refactor_cleanup.py
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0009b_phone_refactor_data'),
    ]

    operations = [
        # Remove the FK first. On SQLite this remakes epa_units; any index
        # that referenced phone_id (like epa_units_phone_i_5d3406_idx) is
        # dropped as a side effect, so no explicit RemoveIndex is needed.
        migrations.RemoveField(model_name='unit', name='phone'),
        # Now drop the whole Phone table.
        migrations.DeleteModel(name='Phone'),
    ]