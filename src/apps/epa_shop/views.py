from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from django.db.models import Sum, F, Q
from django.utils import timezone
from datetime import timedelta

from apps.companies.models import Branch
from .models import (
    Category, Electronic, Smartphone, FeaturePhone, Accessory,
    Sale, Customer, Supplier, StockMovement,
    PurchaseOrder, Warranty, Repair,
)
from .serializers import (
    CategorySerializer, ElectronicSerializer,
    SmartphoneSerializer, FeaturePhoneSerializer,
    AccessorySerializer, SaleSerializer, SaleCreateSerializer,
    CustomerSerializer, BranchSerializer, BranchDetailSerializer,
    SupplierSerializer, StockMovementSerializer, StockMovementCreateSerializer,
    PurchaseOrderSerializer, WarrantySerializer,
    RepairSerializer,
)
from apps.accounts.permissions import IsCompanyAdmin


# ============================================
# COMPANY MIXIN (custom-domain aware)
# ============================================

class CompanyScopedMixin:
    """
    Priority:
      1. request.membership.company (ulichochagua kwenye select-company)
      2. session active_membership_id
      3. request.tenant_company (subdomain - prod)
      4. request.user.company (legacy fallback)
    """
    def get_company(self):
        request = self.request

        membership = getattr(request, 'membership', None)
        if membership and getattr(membership, 'company_id', None):
            return membership.company

        if request.user.is_authenticated:
            mid = request.session.get('active_membership_id')
            if mid:
                from apps.accounts.models import Membership
                m = Membership.objects.select_related('company').filter(
                    pk=mid, user=request.user, is_active=True
                ).first()
                if m:
                    return m.company

        tenant = getattr(request, 'tenant_company', None)
        if tenant is not None:
            user = request.user
            user_company = getattr(user, 'company', None)
            if (
                not user.is_authenticated
                or user.role == 'super_admin'
                or user_company == tenant
            ):
                return tenant

        return getattr(request.user, 'company', None)


# ============================================
# BRANCH VIEWS
# ============================================

class BranchListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    """List and create branches"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def get_serializer_class(self):
        if self.request.method == 'GET':
            return BranchDetailSerializer
        return BranchSerializer

    def get_queryset(self):
        return Branch.objects.filter(company=self.get_company())

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class BranchDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, delete branch"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = BranchSerializer

    def get_queryset(self):
        return Branch.objects.filter(company=self.get_company())


# ============================================
# SUPPLIER VIEWS
# ============================================

class SupplierListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    """List and create suppliers"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = SupplierSerializer

    def get_queryset(self):
        return Supplier.objects.filter(company=self.get_company())

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class SupplierDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, delete supplier"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = SupplierSerializer

    def get_queryset(self):
        return Supplier.objects.filter(company=self.get_company())


# ============================================
# CATEGORY VIEWS
# ============================================

class CategoryListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    """List and create categories"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = CategorySerializer

    def get_queryset(self):
        return Category.objects.filter(company=self.get_company())

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class CategoryDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, delete category"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = CategorySerializer

    def get_queryset(self):
        return Category.objects.filter(company=self.get_company())


# ============================================
# ELECTRONIC VIEWS
# ============================================

class ElectronicListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = ElectronicSerializer

    def get_queryset(self):
        queryset = Electronic.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        category = self.request.query_params.get('category')
        search = self.request.query_params.get('search')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if category:
            queryset = queryset.filter(category_id=category)
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(brand__icontains=search) |
                Q(serial_number__icontains=search)
            )

        return queryset

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class ElectronicDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = ElectronicSerializer

    def get_queryset(self):
        return Electronic.objects.filter(company=self.get_company())


# ============================================
# SMARTPHONE VIEWS
# ============================================

class SmartphoneListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = SmartphoneSerializer

    def get_queryset(self):
        queryset = Smartphone.objects.filter(company=self.get_company())
        condition = self.request.query_params.get('condition')
        search = self.request.query_params.get('search')

        if condition:
            queryset = queryset.filter(condition=condition)
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(brand__icontains=search) |
                Q(imei__icontains=search)
            )

        return queryset

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class SmartphoneDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = SmartphoneSerializer

    def get_queryset(self):
        return Smartphone.objects.filter(company=self.get_company())


# ============================================
# FEATURE PHONE VIEWS
# ============================================

class FeaturePhoneListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = FeaturePhoneSerializer

    def get_queryset(self):
        queryset = FeaturePhone.objects.filter(company=self.get_company())
        condition = self.request.query_params.get('condition')
        search = self.request.query_params.get('search')

        if condition:
            queryset = queryset.filter(condition=condition)
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(brand__icontains=search) |
                Q(imei__icontains=search)
            )

        return queryset

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class FeaturePhoneDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = FeaturePhoneSerializer

    def get_queryset(self):
        return FeaturePhone.objects.filter(company=self.get_company())


# ============================================
# ACCESSORY VIEWS
# ============================================

class AccessoryListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = AccessorySerializer

    def get_queryset(self):
        queryset = Accessory.objects.filter(company=self.get_company())
        accessory_type = self.request.query_params.get('accessory_type')
        search = self.request.query_params.get('search')

        if accessory_type:
            queryset = queryset.filter(accessory_type=accessory_type)
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(brand__icontains=search)
            )

        return queryset

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class AccessoryDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = AccessorySerializer

    def get_queryset(self):
        return Accessory.objects.filter(company=self.get_company())


# ============================================
# SALE VIEWS
# ============================================

class SaleListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return SaleCreateSerializer
        return SaleSerializer

    def get_queryset(self):
        queryset = Sale.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        status_filter = self.request.query_params.get('status')
        date_from = self.request.query_params.get('date_from')
        date_to = self.request.query_params.get('date_to')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if status_filter:
            queryset = queryset.filter(payment_status=status_filter)
        if date_from:
            queryset = queryset.filter(sale_date__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(sale_date__date__lte=date_to)

        return queryset

    def perform_create(self, serializer):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        pos_cashier_user = self.request.user
        pos_cashier = self.request.session.get('pos_cashier') or {}
        pos_cashier_id = pos_cashier.get('id')
        if pos_cashier_id:
            _u = User.objects.filter(pk=pos_cashier_id).first()
            if _u:
                pos_cashier_user = _u

        serializer.save(company=self.get_company(), sold_by=pos_cashier_user)


class SaleDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = SaleSerializer

    def get_queryset(self):
        return Sale.objects.filter(company=self.get_company())


class SaleInvoiceView(CompanyScopedMixin, APIView):
    """Get sale invoice details"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def get(self, request, pk):
        try:
            sale = Sale.objects.get(id=pk, company=self.get_company())
            serializer = SaleSerializer(sale)
            return Response(serializer.data)
        except Sale.DoesNotExist:
            return Response(
                {'error': 'Sale not found'},
                status=status.HTTP_404_NOT_FOUND
            )


# ============================================
# CUSTOMER VIEWS
# ============================================

class CustomerListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = CustomerSerializer

    def get_queryset(self):
        queryset = Customer.objects.filter(company=self.get_company())
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(phone__icontains=search) |
                Q(email__icontains=search)
            )
        return queryset

    def perform_create(self, serializer):
        serializer.save(company=self.get_company())


class CustomerDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = CustomerSerializer

    def get_queryset(self):
        return Customer.objects.filter(company=self.get_company())


# ============================================
# STOCK MOVEMENT VIEWS
# ============================================

class StockMovementListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return StockMovementCreateSerializer
        return StockMovementSerializer

    def get_queryset(self):
        queryset = StockMovement.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        movement_type = self.request.query_params.get('type')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if movement_type:
            queryset = queryset.filter(movement_type=movement_type)

        return queryset.order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(
            company=self.get_company(),
            performed_by=self.request.user
        )


class StockMovementDetailView(CompanyScopedMixin, generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = StockMovementSerializer

    def get_queryset(self):
        return StockMovement.objects.filter(company=self.get_company())


# ============================================
# PURCHASE ORDER VIEWS
# ============================================

class PurchaseOrderListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = PurchaseOrderSerializer

    def get_queryset(self):
        queryset = PurchaseOrder.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        status_filter = self.request.query_params.get('status')
        supplier = self.request.query_params.get('supplier')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if supplier:
            queryset = queryset.filter(supplier_id=supplier)

        return queryset

    def perform_create(self, serializer):
        serializer.save(
            company=self.get_company(),
            created_by=self.request.user
        )


class PurchaseOrderDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = PurchaseOrderSerializer

    def get_queryset(self):
        return PurchaseOrder.objects.filter(company=self.get_company())


class PurchaseOrderReceiveView(CompanyScopedMixin, APIView):
    """Mark purchase order as received and update stock"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def post(self, request, pk):
        company = self.get_company()
        try:
            purchase_order = PurchaseOrder.objects.get(
                id=pk,
                company=company
            )

            purchase_order.status = 'received'
            purchase_order.received_date = timezone.now().date()
            purchase_order.save()

            for item in purchase_order.items.all():
                if item.content_type and item.object_id:
                    product = item.content_type.get_object_for_this_type(id=item.object_id)
                    product.total_quantity_in_stock += item.quantity_ordered
                    product.save()

                    StockMovement.objects.create(
                        company=company,
                        branch=purchase_order.branch,
                        content_type=item.content_type,
                        object_id=item.object_id,
                        movement_type='purchase',
                        quantity=item.quantity_ordered,
                        previous_quantity=product.total_quantity_in_stock - item.quantity_ordered,
                        new_quantity=product.total_quantity_in_stock,
                        reference_id=purchase_order.order_number,
                        reference_model='PurchaseOrder',
                        notes=f'Received from PO #{purchase_order.order_number}',
                        performed_by=request.user
                    )

            serializer = PurchaseOrderSerializer(purchase_order)
            return Response(serializer.data)

        except PurchaseOrder.DoesNotExist:
            return Response(
                {'error': 'Purchase order not found'},
                status=status.HTTP_404_NOT_FOUND
            )


# ============================================
# WARRANTY VIEWS
# ============================================

class WarrantyListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = WarrantySerializer

    def get_queryset(self):
        queryset = Warranty.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        status_filter = self.request.query_params.get('status')
        customer = self.request.query_params.get('customer')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if customer:
            queryset = queryset.filter(customer_id=customer)

        return queryset

    def perform_create(self, serializer):
        import uuid
        warranty_number = f"WAR-{uuid.uuid4().hex[:8].upper()}"
        serializer.save(
            company=self.get_company(),
            warranty_number=warranty_number
        )


class WarrantyDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = WarrantySerializer

    def get_queryset(self):
        return Warranty.objects.filter(company=self.get_company())


# ============================================
# REPAIR VIEWS
# ============================================

class RepairListCreateView(CompanyScopedMixin, generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = RepairSerializer

    def get_queryset(self):
        queryset = Repair.objects.filter(company=self.get_company())
        branch = self.request.query_params.get('branch')
        status_filter = self.request.query_params.get('status')
        priority = self.request.query_params.get('priority')
        customer = self.request.query_params.get('customer')

        if branch:
            queryset = queryset.filter(branch_id=branch)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if priority:
            queryset = queryset.filter(priority=priority)
        if customer:
            queryset = queryset.filter(customer_id=customer)

        return queryset

    def perform_create(self, serializer):
        import uuid
        repair_number = f"REP-{uuid.uuid4().hex[:8].upper()}"
        serializer.save(
            company=self.get_company(),
            created_by=self.request.user,
            repair_number=repair_number
        )


class RepairDetailView(CompanyScopedMixin, generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated, IsCompanyAdmin]
    serializer_class = RepairSerializer

    def get_queryset(self):
        return Repair.objects.filter(company=self.get_company())


class RepairCompleteView(CompanyScopedMixin, APIView):
    """Mark repair as completed"""
    permission_classes = [IsAuthenticated, IsCompanyAdmin]

    def post(self, request, pk):
        try:
            repair = Repair.objects.get(
                id=pk,
                company=self.get_company()
            )

            repair.status = 'completed'
            repair.completed_date = timezone.now()
            repair.solution = request.data.get('solution', repair.solution)
            repair.actual_cost = request.data.get('actual_cost', repair.actual_cost)
            repair.save()

            serializer = RepairSerializer(repair)
            return Response(serializer.data)

        except Repair.DoesNotExist:
            return Response(
                {'error': 'Repair not found'},
                status=status.HTTP_404_NOT_FOUND
            )


# ============================================
# DASHBOARD VIEWS
# ============================================

class EPADashboardView(CompanyScopedMixin, APIView):
    """EPA Shop Dashboard - Company specific"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company = self.get_company()

        today = timezone.now().date()
        week_ago = today - timedelta(days=7)
        month_ago = today - timedelta(days=30)

        total_sales = Sale.objects.filter(company=company).count()
        total_revenue = Sale.objects.filter(
            company=company,
            payment_status='paid'
        ).aggregate(total=Sum('net_amount'))['total'] or 0

        today_sales = Sale.objects.filter(
            company=company,
            sale_date__date=today
        ).count()

        today_revenue = Sale.objects.filter(
            company=company,
            sale_date__date=today,
            payment_status='paid'
        ).aggregate(total=Sum('net_amount'))['total'] or 0

        week_sales = Sale.objects.filter(
            company=company,
            sale_date__date__gte=week_ago
        ).count()

        month_revenue = Sale.objects.filter(
            company=company,
            sale_date__date__gte=month_ago,
            payment_status='paid'
        ).aggregate(total=Sum('net_amount'))['total'] or 0

        electronics_count = Electronic.objects.filter(company=company, is_active=True).count()
        smartphones_count = Smartphone.objects.filter(company=company, is_active=True).count()
        featurephones_count = FeaturePhone.objects.filter(company=company, is_active=True).count()
        accessories_count = Accessory.objects.filter(company=company, is_active=True).count()

        electronic_value = Electronic.objects.filter(company=company).aggregate(
            total=Sum(F('total_quantity_in_stock') * F('purchase_price'))
        )['total'] or 0

        smartphones_value = Smartphone.objects.filter(company=company).aggregate(
            total=Sum(F('total_quantity_in_stock') * F('purchase_price'))
        )['total'] or 0

        featurephones_value = FeaturePhone.objects.filter(company=company).aggregate(
            total=Sum(F('total_quantity_in_stock') * F('purchase_price'))
        )['total'] or 0

        accessories_value = Accessory.objects.filter(company=company).aggregate(
            total=Sum(F('total_quantity_in_stock') * F('purchase_price'))
        )['total'] or 0

        total_stock_value = electronic_value + smartphones_value + featurephones_value + accessories_value

        low_stock_electronics = Electronic.objects.filter(
            company=company,
            total_quantity_in_stock__lte=5
        ).count()

        low_stock_smartphones = Smartphone.objects.filter(
            company=company,
            total_quantity_in_stock__lte=5
        ).count()

        low_stock_featurephones = FeaturePhone.objects.filter(
            company=company,
            total_quantity_in_stock__lte=5
        ).count()

        low_stock_accessories = Accessory.objects.filter(
            company=company,
            total_quantity_in_stock__lte=5
        ).count()

        recent_sales = Sale.objects.filter(
            company=company
        ).order_by('-sale_date')[:10]

        branches = Branch.objects.filter(company=company, is_active=True)
        branch_stats = []
        for branch in branches:
            branch_sales = Sale.objects.filter(
                company=company,
                branch=branch,
                payment_status='paid'
            ).aggregate(total=Sum('net_amount'))['total'] or 0

            branch_stats.append({
                'id': branch.id,
                'name': branch.name,
                'code': branch.code,
                'total_sales': Sale.objects.filter(company=company, branch=branch).count(),
                'total_revenue': branch_sales
            })

        pending_repairs = Repair.objects.filter(
            company=company,
            status__in=['pending', 'in_progress', 'waiting_parts']
        ).count()

        expiring_warranties = Warranty.objects.filter(
            company=company,
            status='active',
            end_date__lte=today + timedelta(days=30)
        ).count()

        return Response({
            'total_sales': total_sales,
            'total_revenue': total_revenue,
            'today_sales': today_sales,
            'today_revenue': today_revenue,
            'week_sales': week_sales,
            'month_revenue': month_revenue,
            'product_counts': {
                'electronics': electronics_count,
                'smartphones': smartphones_count,
                'featurephones': featurephones_count,
                'accessories': accessories_count,
            },
            'stock_value': {
                'total': total_stock_value,
                'electronics': electronic_value,
                'smartphones': smartphones_value,
                'featurephones': featurephones_value,
                'accessories': accessories_value,
            },
            'low_stock': {
                'electronics': low_stock_electronics,
                'smartphones': low_stock_smartphones,
                'featurephones': low_stock_featurephones,
                'accessories': low_stock_accessories,
            },
            'branches': branch_stats,
            'recent_sales': SaleSerializer(recent_sales, many=True).data,
            'pending_repairs': pending_repairs,
            'expiring_warranties': expiring_warranties,
            'timestamp': timezone.now()
        })


# ============================================
# BARCODE / LABEL VIEWS
# ============================================

from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, render
from django.contrib.auth.decorators import login_required

from .barcode_utils import (
    build_label_pdf,
    build_label_sheet_pdf,
    generate_barcode_image,
)


PRODUCT_MODELS = {
    'smartphone':   Smartphone,
    'featurephone': FeaturePhone,
    'electronic':   Electronic,
    'accessory':    Accessory,
}


def _get_product(kind, pk):
    model = PRODUCT_MODELS.get(kind)
    if not model:
        raise Http404("Unknown product type")
    return get_object_or_404(model, pk=pk)


@login_required
def barcode_png(request, kind, pk):
    """Raw PNG of the product's barcode — useful for <img src> previews."""
    product = _get_product(kind, pk)

    if not product.product_code:
        raise Http404("Product has no product code yet")

    buffer = generate_barcode_image(product.product_code)
    return FileResponse(
        buffer,
        content_type='image/png',
        filename=f"{product.product_code}.png",
    )


@login_required
def label_single_pdf(request, kind, pk, size='medium'):
    """Download a single-label PDF (one page, one label)."""
    product = _get_product(kind, pk)
    pdf = build_label_pdf([product], size=size)
    return FileResponse(
        pdf,
        content_type='application/pdf',
        filename=f"label-{product.product_code}.pdf",
    )


@login_required
def labels_bulk_pdf(request, kind):
    """
    Bulk label PDF.
    Query params:
        ids=1,2,3,4          -> product PKs
        size=small|medium|large|square
        sheet=1              -> A4 grid sheet instead of roll
    """
    ids_param = request.GET.get('ids', '')
    ids = [int(i) for i in ids_param.split(',') if i.strip().isdigit()]
    if not ids:
        raise Http404("No product ids supplied")

    model = PRODUCT_MODELS.get(kind)
    if not model:
        raise Http404("Unknown product type")

    products = list(model.objects.filter(pk__in=ids))
    size = request.GET.get('size', 'medium')
    use_sheet = request.GET.get('sheet', '0') == '1'

    if use_sheet:
        pdf = build_label_sheet_pdf(products, size=size)
        filename = f"labels-{kind}-sheet.pdf"
    else:
        pdf = build_label_pdf(products, size=size)
        filename = f"labels-{kind}.pdf"

    return FileResponse(pdf, content_type='application/pdf', filename=filename)


@login_required
def label_print_html(request, kind):
    ids = [int(i) for i in request.GET.get('ids', '').split(',') if i.strip().isdigit()]
    model = PRODUCT_MODELS.get(kind)
    products = model.objects.filter(pk__in=ids) if model else []

    return render(request, 'epa_shop/label_print.html', {
        'products': products,
        'kind': kind,
    })


@login_required
def offline_price_checker(request):
    """
    A static page that loads even when offline.
    It reads products from the Dexie cache (offline_outbox.js).
    """
    return render(request, 'epa_shop/offline_price_checker.html')