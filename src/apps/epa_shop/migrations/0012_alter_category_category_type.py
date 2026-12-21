# apps/epa_shop/migrations/0012_alter_category_category_type.py
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('epa_shop', '0011_fix_unit_contenttype'),
    ]

    operations = [
        migrations.AlterField(
            model_name='category',
            name='category_type',
            field=models.CharField(
                choices=[
                    ('electronics', 'Electronics'),
                    ('smartphone', 'Smartphone'),
                    ('featurephone', 'Feature Phone'),
                    ('accessories', 'Accessories'),
                    ('parts', 'Parts & Components'),
                ],
                max_length=20,
            ),
        ),
    ]