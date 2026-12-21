from django.urls import path
from . import views
from . import dashboard_views
from .api_views import sync_sale, sync_order

app_name = 'epa_shop_api'

urlpatterns = [
    # ============================================
    # WEB DASHBOARD (HTML views)
    # ============================================
    path('dashboard/', dashboard_views.epa_dashboard, name='web-dashboard'),
    path('dashboard/set-pin/action/', dashboard_views.set_dashboard_pin_action, name='set_dashboard_pin_action'),
    path('dashboard/unlock/action/', dashboard_views.dashboard_unlock_action, name='dashboard_unlock_action'),

    # ============================================
    # OFFLINE SYNC
    # ============================================
    path('sales/sync/', sync_sale, name='sync_sale'),
    path('orders/sync/', sync_order, name='sync_order'),
    path('offline-price-checker/', views.offline_price_checker, name='offline_price_checker'),

    # ============================================
    # API DASHBOARD
    # ============================================
    path('api-dashboard/', views.EPADashboardView.as_view(), name='api_dashboard'),

    # ============================================
    # BRANCHES
    # ============================================
    path('branches/', views.BranchListCreateView.as_view(), name='branch_list'),
    path('branches/<int:pk>/', views.BranchDetailView.as_view(), name='branch_detail'),

    # ============================================
    # SUPPLIERS
    # ============================================
    path('suppliers/', views.SupplierListCreateView.as_view(), name='supplier_list'),
    path('suppliers/<int:pk>/', views.SupplierDetailView.as_view(), name='supplier_detail'),

    # ============================================
    # CATEGORIES
    # ============================================
    path('categories/', views.CategoryListCreateView.as_view(), name='category_list'),
    path('categories/<int:pk>/', views.CategoryDetailView.as_view(), name='category_detail'),

    # ============================================
    # ELECTRONICS
    # ============================================
    path('electronics/', views.ElectronicListCreateView.as_view(), name='electronic_list'),
    path('electronics/<int:pk>/', views.ElectronicDetailView.as_view(), name='electronic_detail'),

    # ============================================
    # SMARTPHONES
    # ============================================
    path('smartphones/', views.SmartphoneListCreateView.as_view(), name='smartphone_list'),
    path('smartphones/<int:pk>/', views.SmartphoneDetailView.as_view(), name='smartphone_detail'),

    # ============================================
    # FEATURE PHONES
    # ============================================
    path('featurephones/', views.FeaturePhoneListCreateView.as_view(), name='featurephone_list'),
    path('featurephones/<int:pk>/', views.FeaturePhoneDetailView.as_view(), name='featurephone_detail'),

    # ============================================
    # ACCESSORIES
    # ============================================
    path('accessories/', views.AccessoryListCreateView.as_view(), name='accessory_list'),
    path('accessories/<int:pk>/', views.AccessoryDetailView.as_view(), name='accessory_detail'),

    # ============================================
    # SALES
    # ============================================
    path('sales/', views.SaleListCreateView.as_view(), name='sale_list'),
    path('sales/<int:pk>/', views.SaleDetailView.as_view(), name='sale_detail'),
    path('sales/<int:pk>/invoice/', views.SaleInvoiceView.as_view(), name='sale_invoice'),

    # ============================================
    # CUSTOMERS
    # ============================================
    path('customers/', views.CustomerListCreateView.as_view(), name='customer_list'),
    path('customers/<int:pk>/', views.CustomerDetailView.as_view(), name='customer_detail'),

    # ============================================
    # STOCK MOVEMENTS
    # ============================================
    path('stock-movements/', views.StockMovementListCreateView.as_view(), name='stock_movement_list'),
    path('stock-movements/<int:pk>/', views.StockMovementDetailView.as_view(), name='stock_movement_detail'),

    # ============================================
    # PURCHASE ORDERS
    # ============================================
    path('purchase-orders/', views.PurchaseOrderListCreateView.as_view(), name='purchase_order_list'),
    path('purchase-orders/<int:pk>/', views.PurchaseOrderDetailView.as_view(), name='purchase_order_detail'),
    path('purchase-orders/<int:pk>/receive/', views.PurchaseOrderReceiveView.as_view(), name='purchase_order_receive'),

    # ============================================
    # WARRANTIES
    # ============================================
    path('warranties/', views.WarrantyListCreateView.as_view(), name='warranty_list'),
    path('warranties/<int:pk>/', views.WarrantyDetailView.as_view(), name='warranty_detail'),

    # ============================================
    # REPAIRS
    # ============================================
    path('repairs/', views.RepairListCreateView.as_view(), name='repair_list'),
    path('repairs/<int:pk>/', views.RepairDetailView.as_view(), name='repair_detail'),
    path('repairs/<int:pk>/complete/', views.RepairCompleteView.as_view(), name='repair_complete'),

    # ============================================
    # BARCODE / LABELS
    # ============================================
    path('barcode/<str:kind>/<int:pk>.png', views.barcode_png, name='barcode_png'),
    path('label/<str:kind>/<int:pk>.pdf', views.label_single_pdf, name='label_single_pdf'),
    path('labels/<str:kind>.pdf', views.labels_bulk_pdf, name='labels_bulk_pdf'),
    path('labels/<str:kind>/print/', views.label_print_html, name='label_print_html'),
]