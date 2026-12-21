from rest_framework import serializers
from apps.companies.models import Branch
from .models import (
    Category, Electronic, Smartphone, FeaturePhone, Accessory,
    Sale, SaleItem, Customer, Supplier,
    StockMovement, PurchaseOrder, PurchaseOrderItem,
    Warranty, Repair,
)

# ============================================
# BRANCH SERIALIZERS
# ============================================

class BranchSerializer(serializers.ModelSerializer):
    class Meta:
        model = Branch
        fields = ['id', 'company', 'name', 'code', 'address', 'phone',
                  'email', 'manager', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']


class BranchDetailSerializer(serializers.ModelSerializer):
    manager_name = serializers.CharField(source='manager.get_full_name', read_only=True)

    class Meta:
        model = Branch
        fields = ['id', 'company', 'name', 'code', 'address', 'phone',
                  'email', 'manager', 'manager_name', 'is_active',
                  'created_at', 'updated_at']


# ============================================
# SUPPLIER SERIALIZERS
# ============================================

class SupplierSerializer(serializers.ModelSerializer):
    class Meta:
        model = Supplier
        fields = ['id', 'company', 'name', 'contact_person', 'phone',
                  'email', 'address', 'tax_id', 'website', 'is_active',
                  'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']


# ============================================
# CATEGORY SERIALIZERS
# ============================================

class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ['id', 'company', 'branch', 'name', 'category_type',
                  'description', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']


# ============================================
# PRODUCT SERIALIZERS
# ============================================

class ElectronicSerializer(serializers.ModelSerializer):
    class Meta:
        model = Electronic
        fields = [
            'id', 'company', 'category', 'supplier',
            'name', 'brand', 'model_number', 'serial_number',
            'device_type', 'processor', 'ram', 'storage', 'screen_size', 'color',
            'purchase_price', 'selling_price', 'best_price',
            'total_quantity_in_stock',
            'image', 'warranty_period_months', 'warranty_expiry',
            'owner', 'product_code', 'barcode',
            'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'product_code']


class SmartphoneSerializer(serializers.ModelSerializer):
    class Meta:
        model = Smartphone
        fields = [
            'id', 'company', 'category', 'supplier',
            'name', 'brand', 'model', 'imei',
            'color', 'storage_capacity', 'ram', 'screen_size', 'battery_capacity',
            'condition', 'purchase_price', 'selling_price', 'best_price',
            'total_quantity_in_stock',
            'image', 'warranty_period_months', 'warranty_expiry',
            'owner', 'network_type', 'memory_card', 'features',
            'product_code', 'barcode',
            'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'product_code']


class FeaturePhoneSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeaturePhone
        fields = [
            'id', 'company', 'category', 'supplier',
            'name', 'brand', 'model', 'imei',
            'color', 'storage_capacity', 'ram', 'screen_size', 'battery_capacity',
            'condition', 'purchase_price', 'selling_price', 'best_price',
            'total_quantity_in_stock',
            'image', 'warranty_period_months', 'warranty_expiry',
            'owner', 'network_type', 'features',
            'product_code', 'barcode',
            'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'product_code']


class AccessorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Accessory
        fields = [
            'id', 'company', 'category', 'supplier',
            'name', 'brand', 'accessory_type', 'model', 'compatible_phone_models',
            'purchase_price', 'selling_price', 'best_price',
            'total_quantity_in_stock',
            'image', 'warranty_period_months',
            'owner', 'product_code', 'barcode',
            'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'product_code']


# ============================================
# SALE SERIALIZERS
# ============================================

class SaleItemSerializer(serializers.ModelSerializer):
    """
    Serializes individual sale lines.

    `unit_cost` and `cogs_amount` are READ-ONLY:
      • Exposed on GET so reports/API consumers can see frozen historical COGS
      • Rejected on POST/PUT so clients cannot forge or override COGS
      • Server-side creation (SaleCreateSerializer.create) computes them
    """
    class Meta:
        model = SaleItem
        fields = [
            'id', 'sale', 'content_type', 'object_id',
            'item_name', 'item_sku', 'quantity', 'unit_price', 'total_price',
            'unit_cost', 'cogs_amount',
        ]
        read_only_fields = ['total_price', 'unit_cost', 'cogs_amount']
        extra_kwargs = {'sale': {'required': False}}


class SaleSerializer(serializers.ModelSerializer):
    items = SaleItemSerializer(many=True, read_only=True)
    item_count = serializers.ReadOnlyField()
    customer_name_display = serializers.CharField(source='customer_name', read_only=True)

    class Meta:
        model = Sale
        fields = [
            'id', 'company', 'branch', 'customer',
            'customer_name', 'customer_phone', 'customer_email',
            'total_amount', 'discount', 'tax', 'net_amount',
            'cogs_amount',
            'payment_status', 'payment_method',
            'sold_by', 'sale_date',
            'created_at', 'updated_at',
            'items', 'item_count', 'customer_name_display'
        ]
        read_only_fields = ['created_at', 'updated_at', 'net_amount', 'cogs_amount']


class SaleCreateSerializer(serializers.ModelSerializer):
    """
    Creates a Sale with nested SaleItems.

    IMPORTANT: This serializer is the API-equivalent of the POS / single-sale
    flows in `sale_views.py`. It MUST snapshot historical COGS for every line
    (unit_cost + cogs_amount on SaleItem, plus cogs_amount on Sale). Otherwise
    API-created sales would silently corrupt COGS reporting.
    """
    items = SaleItemSerializer(many=True)

    class Meta:
        model = Sale
        fields = [
            'company', 'branch', 'customer',
            'customer_name', 'customer_phone', 'customer_email',
            'discount', 'tax', 'payment_method',
            'items'
        ]

    def create(self, validated_data):
        from decimal import Decimal

        items_data = validated_data.pop('items')
        validated_data.setdefault('total_amount', Decimal('0.00'))
        validated_data.setdefault('net_amount', Decimal('0.00'))
        validated_data.setdefault('cogs_amount', Decimal('0.00'))
        sale = Sale.objects.create(**validated_data)

        total_amount = Decimal('0.00')
        running_cogs = Decimal('0.00')

        for item_data in items_data:
            item_data['sale'] = sale
            item_data['total_price'] = (
                Decimal(str(item_data['quantity'])) *
                Decimal(str(item_data['unit_price']))
            )
            total_amount += item_data['total_price']

            # ── Snapshot historical COGS for this line ──
            product = None
            if item_data.get('content_type') and item_data.get('object_id'):
                try:
                    product = item_data['content_type'].get_object_for_this_type(
                        id=item_data['object_id']
                    )
                except Exception:
                    product = None

            if product and getattr(product, 'purchase_price', None):
                unit_cost = Decimal(str(product.purchase_price))
            else:
                unit_cost = Decimal(str(item_data['unit_price'])) * Decimal('0.7')

            unit_cost = unit_cost.quantize(Decimal('0.01'))
            line_cogs = (
                unit_cost * Decimal(str(item_data['quantity']))
            ).quantize(Decimal('0.01'))

            item_data['unit_cost'] = unit_cost
            item_data['cogs_amount'] = line_cogs
            running_cogs += line_cogs

            # -- Decrement stock, fail if insufficient --
            if product is not None:
                from rest_framework.exceptions import ValidationError
                qty = int(item_data['quantity'])
                stock = getattr(product, 'total_quantity_in_stock', 0) or 0
                if stock < qty:
                    raise ValidationError(
                        f"Insufficient stock for {getattr(product, 'name', 'product')}: "
                        f"have {stock}, need {qty}"
                    )
                product.total_quantity_in_stock = stock - qty
                product.save(update_fields=['total_quantity_in_stock'])

            SaleItem.objects.create(**item_data)

        sale.total_amount = total_amount
        sale.net_amount = total_amount - sale.discount + sale.tax
        sale.cogs_amount = running_cogs
        sale.save()
        return sale


# ============================================
# CUSTOMER SERIALIZERS
# ============================================

class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Customer
        fields = [
            'id', 'company', 'branch', 'name', 'phone', 'email', 'address',
            'total_purchases', 'visit_count', 'last_visit', 'loyalty_points',
            'is_active', 'created_at', 'updated_at'
        ]
        read_only_fields = ['created_at', 'updated_at', 'total_purchases', 'visit_count']


# ============================================
# STOCK MOVEMENT SERIALIZERS
# ============================================

class StockMovementSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product', read_only=True)

    class Meta:
        model = StockMovement
        fields = [
            'id', 'company', 'branch', 'content_type', 'object_id',
            'product_name', 'movement_type', 'quantity',
            'previous_quantity', 'new_quantity',
            'reference_id', 'reference_model', 'notes',
            'performed_by', 'created_at'
        ]
        read_only_fields = ['created_at', 'previous_quantity', 'new_quantity']


class StockMovementCreateSerializer(serializers.ModelSerializer):
    """
    Creates a StockMovement AND atomically adjusts the product's stock.

    Wrapped in transaction.atomic() with select_for_update() so two
    concurrent API calls cannot corrupt quantity_in_stock.
    """
    class Meta:
        model = StockMovement
        fields = [
            'company', 'branch', 'content_type', 'object_id',
            'movement_type', 'quantity', 'reference_id', 'reference_model', 'notes'
        ]

    def create(self, validated_data):
        from django.db import transaction

        content_type = validated_data['content_type']
        object_id = validated_data['object_id']
        quantity = validated_data['quantity']

        model_class = content_type.model_class()

        with transaction.atomic():
            product = model_class.objects.select_for_update().get(id=object_id)

            validated_data['previous_quantity'] = product.total_quantity_in_stock

            product.total_quantity_in_stock += quantity
            product.save(update_fields=['total_quantity_in_stock'])

            validated_data['new_quantity'] = product.total_quantity_in_stock

            return super().create(validated_data)


# ============================================
# PURCHASE ORDER SERIALIZERS
# ============================================

class PurchaseOrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product', read_only=True)

    class Meta:
        model = PurchaseOrderItem
        fields = [
            'id', 'purchase_order', 'content_type', 'object_id',
            'product_name', 'quantity_ordered', 'quantity_received',
            'unit_price', 'total_price', 'created_at', 'updated_at'
        ]
        read_only_fields = ['created_at', 'updated_at']


class PurchaseOrderSerializer(serializers.ModelSerializer):
    items = PurchaseOrderItemSerializer(many=True, read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            'id', 'company', 'branch', 'supplier', 'supplier_name',
            'order_number', 'order_date', 'expected_delivery_date',
            'received_date', 'subtotal', 'tax', 'total_amount',
            'status', 'notes', 'created_by', 'created_by_name',
            'created_at', 'updated_at', 'items'
        ]
        read_only_fields = ['created_at', 'updated_at']


# ============================================
# WARRANTY SERIALIZERS
# ============================================

class WarrantySerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product', read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    is_expired = serializers.ReadOnlyField()

    class Meta:
        model = Warranty
        fields = [
            'id', 'company', 'branch', 'sale', 'customer', 'customer_name',
            'content_type', 'object_id', 'product_name', 'serial_number',
            'warranty_number', 'start_date', 'end_date', 'status',
            'terms_conditions', 'notes', 'created_at', 'updated_at',
            'is_expired'
        ]
        read_only_fields = ['created_at', 'updated_at', 'warranty_number']


# ============================================
# REPAIR SERIALIZERS
# ============================================

class RepairSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product', read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    assigned_to_name = serializers.CharField(source='assigned_to.get_full_name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True)

    class Meta:
        model = Repair
        fields = [
            'id', 'company', 'branch', 'customer', 'customer_name',
            'warranty', 'content_type', 'object_id', 'product_name',
            'serial_number', 'repair_number', 'issue_description',
            'diagnosis', 'solution', 'status', 'priority',
            'estimated_cost', 'actual_cost',
            'received_date', 'completed_date',
            'assigned_to', 'assigned_to_name',
            'created_by', 'created_by_name',
            'notes', 'created_at', 'updated_at'
        ]
        read_only_fields = ['created_at', 'updated_at', 'repair_number']