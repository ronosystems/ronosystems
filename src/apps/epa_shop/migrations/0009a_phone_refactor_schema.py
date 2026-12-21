# apps/epa_shop/migrations/0009a_phone_refactor_schema.py
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('companies', '0003_company_secondary_color'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('epa_shop', '0008_alter_accessory_unique_together_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='FeaturePhone',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('product_code', models.CharField(blank=True, db_index=True, max_length=20, null=True)),
                ('barcode', models.CharField(blank=True, db_index=True, max_length=100, null=True)),
                ('name', models.CharField(max_length=200)),
                ('brand', models.CharField(max_length=100)),
                ('model', models.CharField(max_length=100)),
                ('imei', models.CharField(blank=True, db_index=True, max_length=15, null=True)),
                ('color', models.CharField(max_length=50)),
                ('storage_capacity', models.CharField(max_length=50)),
                ('ram', models.CharField(blank=True, max_length=20)),
                ('screen_size', models.CharField(max_length=20)),
                ('battery_capacity', models.CharField(max_length=20)),
                ('condition', models.CharField(choices=[('new', 'New'), ('used', 'Used'), ('refurbished', 'Refurbished')], default='new', max_length=20)),
                ('purchase_price', models.DecimalField(decimal_places=2, max_digits=10)),
                ('selling_price', models.DecimalField(decimal_places=2, max_digits=10)),
                ('best_price', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('total_quantity_in_stock', models.IntegerField(default=0)),
                ('image', models.ImageField(blank=True, max_length=500, null=True, upload_to='epa_shop/featurephones/%Y/%m/')),
                ('warranty_period_months', models.IntegerField(default=12)),
                ('warranty_expiry', models.DateField(blank=True, null=True)),
                ('network_type', models.CharField(blank=True, choices=[('2g', '2G'), ('3g', '3G'), ('4g', '4G'), ('dual_sim', 'Dual SIM')], max_length=20, null=True)),
                ('features', models.TextField(blank=True, null=True)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={'db_table': 'epa_featurephones', 'ordering': ['-created_at']},
        ),
        migrations.CreateModel(
            name='Smartphone',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('product_code', models.CharField(blank=True, db_index=True, max_length=20, null=True)),
                ('barcode', models.CharField(blank=True, db_index=True, max_length=100, null=True)),
                ('name', models.CharField(max_length=200)),
                ('brand', models.CharField(max_length=100)),
                ('model', models.CharField(max_length=100)),
                ('imei', models.CharField(blank=True, db_index=True, max_length=15, null=True)),
                ('color', models.CharField(max_length=50)),
                ('storage_capacity', models.CharField(max_length=50)),
                ('ram', models.CharField(max_length=20)),
                ('screen_size', models.CharField(max_length=20)),
                ('battery_capacity', models.CharField(max_length=20)),
                ('condition', models.CharField(choices=[('new', 'New'), ('used', 'Used'), ('refurbished', 'Refurbished')], default='new', max_length=20)),
                ('purchase_price', models.DecimalField(decimal_places=2, max_digits=10)),
                ('selling_price', models.DecimalField(decimal_places=2, max_digits=10)),
                ('best_price', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('total_quantity_in_stock', models.IntegerField(default=0)),
                ('image', models.ImageField(blank=True, max_length=500, null=True, upload_to='epa_shop/smartphones/%Y/%m/')),
                ('warranty_period_months', models.IntegerField(default=12)),
                ('warranty_expiry', models.DateField(blank=True, null=True)),
                ('network_type', models.CharField(blank=True, choices=[('2g', '2G'), ('3g', '3G'), ('4g', '4G'), ('dual_sim', 'Dual SIM')], max_length=20, null=True)),
                ('memory_card', models.CharField(choices=[('yes', 'Yes'), ('no', 'No')], default='no', max_length=10)),
                ('features', models.TextField(blank=True, null=True)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={'db_table': 'epa_smartphones', 'ordering': ['-created_at']},
        ),
        # --- new nullable company FKs ---
        migrations.AddField(
            model_name='purchaseorderitem', name='company',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='purchase_order_items', to='companies.company'),
        ),
        migrations.AddField(
            model_name='returnitem', name='company',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='return_items', to='companies.company'),
        ),
        migrations.AddField(
            model_name='saleitem', name='company',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='sale_items', to='companies.company'),
        ),
        migrations.AddField(
            model_name='unit', name='company',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='units', to='companies.company'),
        ),
        # --- other AlterField / AlterUniqueTogether kept in schema step ---
        migrations.AlterField(
            model_name='cogsaccount', name='account_code',
            field=models.CharField(max_length=50),
        ),
        migrations.AlterField(
            model_name='productimage', name='content_type',
            field=models.ForeignKey(limit_choices_to={'app_label': 'epa_shop', 'model__in': ['smartphone', 'featurephone', 'electronic', 'accessory']}, on_delete=django.db.models.deletion.CASCADE, to='contenttypes.contenttype'),
        ),
        migrations.AlterField(
            model_name='purchaseorder', name='order_number',
            field=models.CharField(max_length=50),
        ),
        migrations.AlterField(
            model_name='purchaserecord', name='purchase_number',
            field=models.CharField(max_length=50),
        ),
        migrations.AlterField(
            model_name='repair', name='repair_number',
            field=models.CharField(max_length=50),
        ),
        migrations.AlterField(
            model_name='saleitem', name='content_type',
            field=models.ForeignKey(limit_choices_to={'app_label': 'epa_shop', 'model__in': ['electronic', 'smartphone', 'featurephone', 'accessory']}, on_delete=django.db.models.deletion.CASCADE, to='contenttypes.contenttype'),
        ),
        migrations.AlterField(
            model_name='stocktransfer', name='transfer_number',
            field=models.CharField(blank=True, max_length=50),
        ),
        migrations.AlterField(
            model_name='unit', name='identifier',
            field=models.CharField(db_index=True, max_length=100),
        ),
        migrations.AlterField(
            model_name='warranty', name='warranty_number',
            field=models.CharField(max_length=50),
        ),
        migrations.AlterUniqueTogether(name='cogsaccount', unique_together={('company', 'account_code')}),
        migrations.AlterUniqueTogether(name='purchaseorder', unique_together={('company', 'order_number')}),
        migrations.AlterUniqueTogether(name='purchaserecord', unique_together={('company', 'purchase_number')}),
        migrations.AlterUniqueTogether(name='repair', unique_together={('company', 'repair_number')}),
        migrations.AlterUniqueTogether(name='stocktransfer', unique_together={('company', 'transfer_number')}),
        migrations.AlterUniqueTogether(name='warranty', unique_together={('company', 'warranty_number')}),
        # --- indexes for new company FKs ---
        migrations.AddIndex(model_name='purchaseorderitem',
            index=models.Index(fields=['company', 'purchase_order'], name='epa_purchas_company_e77ec7_idx')),
        migrations.AddIndex(model_name='returnitem',
            index=models.Index(fields=['company', 'sale'], name='epa_shop_re_company_e727f8_idx')),
        migrations.AddIndex(model_name='saleitem',
            index=models.Index(fields=['company', 'sale'], name='epa_sale_it_company_1fddfe_idx')),
        # --- Smartphone / FeaturePhone FK fields ---
        migrations.AddField(
            model_name='featurephone', name='category',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='featurephones', to='epa_shop.category'),
        ),
        migrations.AddField(
            model_name='featurephone', name='company',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='epa_featurephone_products', to='companies.company'),
        ),
        migrations.AddField(
            model_name='featurephone', name='owner',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='featurephones', to='epa_shop.owner'),
        ),
        migrations.AddField(
            model_name='featurephone', name='supplier',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='featurephones', to='epa_shop.supplier'),
        ),
        migrations.AddField(
            model_name='unit', name='featurephone',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='units', to='epa_shop.featurephone'),
        ),
        migrations.AddField(
            model_name='smartphone', name='category',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='smartphones', to='epa_shop.category'),
        ),
        migrations.AddField(
            model_name='smartphone', name='company',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='epa_smartphone_products', to='companies.company'),
        ),
        migrations.AddField(
            model_name='smartphone', name='owner',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='smartphones', to='epa_shop.owner'),
        ),
        migrations.AddField(
            model_name='smartphone', name='supplier',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='smartphones', to='epa_shop.supplier'),
        ),
        migrations.AddField(
            model_name='unit', name='smartphone',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='units', to='epa_shop.smartphone'),
        ),
        # --- indexes / constraint on Unit ---
        migrations.AddIndex(model_name='unit',
            index=models.Index(fields=['company', 'identifier'], name='epa_units_company_111ce9_idx')),
        migrations.AddIndex(model_name='unit',
            index=models.Index(fields=['smartphone', 'status'], name='epa_units_smartph_b0b12d_idx')),
        migrations.AddIndex(model_name='unit',
            index=models.Index(fields=['featurephone', 'status'], name='epa_units_feature_eb7183_idx')),
        migrations.AddConstraint(
            model_name='unit',
            constraint=models.UniqueConstraint(condition=models.Q(('unit_type', 'imei')), fields=('identifier',), name='unique_imei_globally'),
        ),
        # --- featurephone / smartphone indexes + unique_together ---
        migrations.AddIndex(model_name='featurephone',
            index=models.Index(fields=['company', 'is_active'], name='epa_feature_company_48bca0_idx')),
        migrations.AddIndex(model_name='featurephone',
            index=models.Index(fields=['imei'], name='epa_feature_imei_36d0ed_idx')),
        migrations.AddIndex(model_name='featurephone',
            index=models.Index(fields=['owner'], name='epa_feature_owner_i_6bf08b_idx')),
        migrations.AddIndex(model_name='featurephone',
            index=models.Index(fields=['product_code'], name='epa_feature_product_825cd6_idx')),
        migrations.AddIndex(model_name='featurephone',
            index=models.Index(fields=['company', 'barcode'], name='epa_feature_company_e687bf_idx')),
        migrations.AlterUniqueTogether(name='featurephone',
            unique_together={('company', 'barcode'), ('company', 'product_code')}),
        migrations.AddIndex(model_name='smartphone',
            index=models.Index(fields=['company', 'is_active'], name='epa_smartph_company_294acc_idx')),
        migrations.AddIndex(model_name='smartphone',
            index=models.Index(fields=['imei'], name='epa_smartph_imei_85949d_idx')),
        migrations.AddIndex(model_name='smartphone',
            index=models.Index(fields=['owner'], name='epa_smartph_owner_i_bdfb77_idx')),
        migrations.AddIndex(model_name='smartphone',
            index=models.Index(fields=['product_code'], name='epa_smartph_product_b6c2fd_idx')),
        migrations.AddIndex(model_name='smartphone',
            index=models.Index(fields=['company', 'barcode'], name='epa_smartph_company_3a69b4_idx')),
        migrations.AlterUniqueTogether(name='smartphone',
            unique_together={('company', 'barcode'), ('company', 'product_code')}),
    ]