from django.urls import path
from .views import *
from .customer_contact_views import customer_contacts_view
from .leaderboard_views import seller_order_leaderboard_view


urlpatterns = [
    # Authentication
    path('auth/register/', register_view, name='register'),
    path('auth/login/', login_view, name='login'),
    path('auth/logout/', logout_view, name='logout'),
    path('auth/refresh/', refresh_token_view, name='refresh'),
    path(
        'auth/password-reset/request/',
        password_reset_request_view,
        name='password_reset_request',
    ),
    path(
        'auth/password-reset/confirm/',
        password_reset_confirm_view,
        name='password_reset_confirm',
    ),
    path('become-agent/', become_agent_view, name='become-agent'),
    
    # Current User
    path('user/me/', get_current_user_view, name='current_user'),
    path('user/change-password/', change_password_view, name='change_password'),
    
    # Users (Admin)
    path('users/', get_users_view, name='users'),
    path('users/<uuid:user_id>/', get_user_detail_view, name='user_detail'),
    path('users/<uuid:user_id>/update/', update_user_view, name='update_user'),
    path('users/<uuid:user_id>/status/', update_user_status_view, name='update_user_status'),
    path('users/<uuid:user_id>/update-role/', update_user_role_view, name='update_role'),
    path('registration-fees/', manage_registration_fees, name='manage_registration_fees'),
    path('customer-contacts/', customer_contacts_view, name='customer_contacts'),
    path('site-settings/public/', get_public_site_settings, name='public_site_settings'),
    
    # Agent Profiles
    path('profiles/', get_agent_profiles_view, name='profiles'),
    path('profiles/<uuid:profile_id>/', get_agent_profile_detail_view, name='profile_detail'),
    path('profiles/<uuid:profile_id>/update/', update_agent_profile_view, name='update_profile'),
    path('agents/<uuid:agent_id>/sub-agents/', get_agent_sub_agents_view, name='agent_sub_agents'),
    path('agents/<uuid:agent_id>/become-sub-agent/', become_sub_agent_view, name='become_sub_agent'),
    path('agent-by-store/', get_agent_by_store_url, name='agent_by_store_url'),
    path('agent-from-host/', get_agent_from_host, name='agent_from_host'),

    path('agent/sub-agents/', agent_sub_agents_view, name='agent_sub_agents'),

    path('registration/initiate-payment/', initiate_registration_payment, name='initiate_registration_payment'),
    path('registration/status/', registration_status, name='check_registration_status'),
    path('agent/sub-agent-fee/', manage_sub_agent_registration_fee, name='manage_sub_agent_fee'),
    path('agent/sub-agent-fee/reset/', reset_sub_agent_registration_fee, name='reset_sub_agent_fee'),


    # Wallet
    path('wallet/', get_wallet_view, name='wallet'),
    path('wallet/<uuid:user_id>/', get_user_wallet_view, name='user_wallet'),
    
    # Transactions
    path('transactions/', get_transactions_view, name='transactions'),
    path('transactions/create/', create_transaction_view, name='create_transaction'),
    path('transactions/<uuid:transaction_id>/', get_transaction_detail_view, name='transaction_detail'),
    path('transactions/summary/', get_wallet_transactions_view, name='transaction_summary'),
    
    # Dashboard
    path('dashboard/stats/', get_dashboard_stats_view, name='dashboard_stats'),
    path(
        'leaderboards/seller-orders/',
        seller_order_leaderboard_view,
        name='seller_order_leaderboard',
    ),



    path('notices/', notice_list_create_view, name='notice_list_create'),
    path('notices/<uuid:notice_id>/', notice_detail_view, name='notice_detail'),
    path('notices/<uuid:notice_id>/toggle-display/', toggle_notice_display, name='toggle_notice_display'),
    path('notices/active/', get_active_notices_view, name='get_active_notices'),



    # Withdrawals
    path('withdrawals/', withdrawal_list_create_view, name='withdrawal_list_create'),
    path('withdrawals/<uuid:withdrawal_id>/', withdrawal_detail_view, name='withdrawal_detail'),
    path('withdrawals/<uuid:withdrawal_id>/update/', withdrawal_admin_update_view, name='withdrawal_admin_update'),
    path('withdrawals/summary/', withdrawal_summary_view, name='withdrawal_summary'),
]
