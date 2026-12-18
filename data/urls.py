from django.urls import path
from . import views
from . import utility_views


urlpatterns = [
    # Utility bills and subscriptions
    path('utilities/services/', utility_views.utility_service_list, name='utility_service_list'),
    path('utilities/lookup/', utility_views.utility_lookup, name='utility_lookup'),
    path('utility-orders/', utility_views.utility_order_list_create, name='utility_order_list_create'),
    path('utility-orders/<uuid:order_id>/', utility_views.utility_order_detail, name='utility_order_detail'),
    path('utility-orders/<uuid:order_id>/pay/', utility_views.initiate_utility_payment, name='initiate_utility_payment'),
    path('utility-orders/<uuid:order_id>/verify-payment/', utility_views.verify_utility_payment, name='verify_utility_payment'),
 
    # Recipients
    path('recipients/', views.recipient_list_create_view, name='recipient_list_create'),
    path('recipients/<uuid:recipient_id>/', views.recipient_detail_view, name='recipient_detail'),
    
    # Data Packages
    path('packages/', views.package_list_create_view, name='package_list_create'),
    path('packages/<uuid:package_id>/', views.package_detail_view, name='package_detail'),
    
    # Package Pricing   
    path('pricing/', views.pricing_list_view, name='pricing_list'),
    path('pricing/create/', views.pricing_create_view, name='pricing_create'),
    path('pricing/<uuid:pricing_id>/', views.pricing_detail_view, name='pricing_detail'),
    path('pricing/bulk-update/', views.bulk_pricing_update_view, name='bulk_pricing_update'),
    path('sub-agent-pricing/', views.get_sub_agent_pricing_detail, name='sub_agent_pricing_detail'),
    
    
    # Orders
    path('guest/orders/', views.guest_order_list_create_view, name='guest_order_list_create'),
    path('guest/orders/claim/', views.claim_guest_orders_view, name='claim_guest_orders'),
    path('guest/orders/<uuid:order_id>/', views.guest_order_detail_view, name='guest_order_detail'),
    path('guest/orders/<uuid:order_id>/pay/', views.initiate_guest_payment, name='initiate_guest_payment'),
    path('guest/orders/<uuid:order_id>/verify-payment/', views.verify_guest_payment, name='verify_guest_payment'),
    path('guest/orders/<uuid:order_id>/track/', views.guest_order_track_status_view, name='guest_order_track_status'),

    path('orders/', views.order_list_create_view, name='order_list_create'),
    path('delivery-stats/', views.delivery_stats_view, name='delivery_stats'),
    path('orders/track-recent/', views.recent_order_track_status_view, name='recent_order_track_status'),
    path('orders/<uuid:order_id>/', views.order_detail_view, name='order_detail'),
    path('orders/<uuid:order_id>/status/', views.order_status_update_view, name='order_status_update'),
    path('orders/<uuid:order_id>/logs/', views.order_status_logs_view, name='order_status_logs'),
    path('orders/summary/', views.order_summary_view, name='order_summary'),


    path('orders/<uuid:order_id>/pay/', views.initiate_payment, name='initiate_payment'),
    path('orders/<uuid:order_id>/verify-payment/', views.verify_payment, name='verify_payment'),
    
    # Webhook
    path('webhook/paystack/', views.paystack_webhook, name='paystack_webhook'),
    
    # Admin actions
    path('orders/<uuid:order_id>/retry/', views.retry_order, name='retry_order'),
    path('orders/<uuid:order_id>/refund/', views.refund_order, name='refund_order'),

    path('orders/<uuid:order_id>/track/', views.order_track_status_view, name='order_track_status'),
]










