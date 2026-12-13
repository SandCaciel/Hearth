from django.urls import path

from core import views

urlpatterns = [
    # PWA Service Worker & Manifest
    path("manifest.json", views.pwa_manifest, name="pwa_manifest"),
    path("sw.js", views.service_worker, name="service_worker"),

    # Auth & Households
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("pending/", views.pending_approval_view, name="pending_approval"),
    path("auth/oidc/login/", views.oidc_login_start, name="oidc_login"),
    path("auth/oidc/callback/", views.oidc_login_callback, name="oidc_callback"),
    path("household/switch/<slug:slug>/", views.switch_household_view, name="switch_household"),

    # Core 5 Tabs + Traffic Full Corridor View
    path("", views.home_view, name="home"),
    path("tasks/", views.tasks_view, name="tasks"),
    path("budget/", views.budget_view, name="budget"),
    path("meals/", views.meals_view, name="meals"),
    path("traffic/", views.traffic_view, name="traffic"),
    path("settings/", views.settings_view, name="settings"),

    # Task Actions
    path("tasks/create/", views.task_create_view, name="task_create"),
    path("tasks/<int:task_id>/edit/", views.task_edit_view, name="task_edit"),
    path("tasks/<int:task_id>/complete/", views.task_complete_view, name="task_complete"),
    path("tasks/<int:task_id>/status/", views.task_status_view, name="task_status"),
    path("tasks/<int:task_id>/delete/", views.task_delete_view, name="task_delete"),
    path("tasks/kanban/columns/add/", views.kanban_column_add_view, name="kanban_column_add"),
    path("tasks/kanban/columns/edit/", views.kanban_column_edit_view, name="kanban_column_edit"),
    path("tasks/kanban/columns/delete/", views.kanban_column_delete_view, name="kanban_column_delete"),
    path("tasks/<int:task_id>/attachments/upload/", views.task_attachment_upload_view, name="task_attachment_upload"),
    path("tasks/attachments/<int:att_id>/download/", views.task_attachment_download_view, name="task_attachment_download"),
    path("tasks/attachments/<int:att_id>/delete/", views.task_attachment_delete_view, name="task_attachment_delete"),

    # Budget, Bills, Ledger, Sinking Funds & AI Receipt Scanner
    path("budget/income/", views.update_income_view, name="update_income"),
    path("budget/bill/create/", views.bill_create_view, name="bill_create"),
    path("budget/bill/<int:bill_id>/edit/", views.bill_edit_view, name="bill_edit"),
    path("budget/bill/<int:bill_id>/delete/", views.bill_delete_view, name="bill_delete"),
    path("budget/transaction/create/", views.transaction_create_view, name="transaction_create"),
    path("budget/transaction/<int:tx_id>/edit/", views.transaction_edit_view, name="transaction_edit"),
    path("budget/transaction/<int:tx_id>/delete/", views.transaction_delete_view, name="transaction_delete"),
    path("budget/deposit/create/", views.deposit_create_view, name="deposit_create"),
    path("budget/receipt-scan/", views.receipt_scan_view, name="receipt_scan"),
    path("budget/category/create/", views.category_create_view, name="category_create"),
    path("budget/category/<int:cat_id>/edit/", views.category_edit_view, name="category_edit"),
    path("budget/category/<int:cat_id>/delete/", views.category_delete_view, name="category_delete"),
    path("budget/fund/create/", views.sinking_fund_create_view, name="sinking_fund_create"),
    path("budget/fund/<int:fund_id>/edit/", views.sinking_fund_edit_view, name="sinking_fund_edit"),
    path("budget/fund/<int:fund_id>/contribute/", views.sinking_fund_contribute_view, name="sinking_fund_contribute"),
    path("budget/fund/<int:fund_id>/delete/", views.sinking_fund_delete_view, name="sinking_fund_delete"),
    path("budget/savings/create/", views.savings_create_view, name="savings_create"),
    path("budget/savings/<int:account_id>/edit/", views.savings_edit_view, name="savings_edit"),
    path("budget/savings/<int:account_id>/adjust/", views.savings_adjust_view, name="savings_adjust"),
    path("budget/savings/<int:account_id>/delete/", views.savings_delete_view, name="savings_delete"),
    path("budget/debt/create/", views.debt_create_view, name="debt_create"),
    path("budget/debt/<int:debt_id>/edit/", views.debt_edit_view, name="debt_edit"),
    path("budget/debt/<int:debt_id>/payment/", views.debt_payment_view, name="debt_payment"),
    path("budget/debt/<int:debt_id>/delete/", views.debt_delete_view, name="debt_delete"),
    path("budget/vehicles/create/", views.vehicle_create_view, name="vehicle_create"),
    path("budget/vehicles/<int:vehicle_id>/edit/", views.vehicle_edit_view, name="vehicle_edit"),
    path("budget/vehicles/<int:vehicle_id>/delete/", views.vehicle_delete_view, name="vehicle_delete"),
    path("budget/vehicles/<int:vehicle_id>/log/", views.vehicle_monthly_log_save_view, name="vehicle_monthly_log_save"),
    path("budget/vehicles/entry/create/", views.vehicle_entry_create_view, name="vehicle_entry_create"),
    path("budget/vehicles/entry/<int:entry_id>/edit/", views.vehicle_entry_edit_view, name="vehicle_entry_edit"),
    path("budget/vehicles/entry/<int:entry_id>/complete/", views.vehicle_entry_complete_view, name="vehicle_entry_complete"),
    path("budget/vehicles/entry/<int:entry_id>/delete/", views.vehicle_entry_delete_view, name="vehicle_entry_delete"),

    # Mealie Actions
    path("meals/random/", views.meals_random_view, name="meals_random"),
    path("meals/shopping/toggle/<str:item_id>/", views.meals_toggle_item_view, name="meals_toggle_item"),
    path("meals/shopping/finish/", views.meals_finish_trip_view, name="meals_finish_trip"),

    # Google Calendar OAuth & Sync
    path("integrations/google-calendar/connect/", views.google_calendar_connect, name="google_calendar_connect"),
    path("integrations/google-calendar/callback/", views.google_calendar_callback, name="google_calendar_callback"),
    path("integrations/google-calendar/sync/", views.google_calendar_sync_now, name="google_calendar_sync"),
    path("integrations/google-calendar/ics/", views.google_calendar_save_ics, name="google_calendar_save_ics"),
    path("integrations/google-calendar/share/", views.google_calendar_toggle_share, name="google_calendar_toggle_share"),
    path("integrations/google-calendar/disconnect/", views.google_calendar_disconnect, name="google_calendar_disconnect"),

    # Traffic Camera Actions
    path("traffic/toggle/", views.traffic_toggle_view, name="traffic_toggle"),
    path("traffic/refresh/", views.traffic_refresh_view, name="traffic_refresh"),
    path("traffic/add/", views.traffic_add_camera_view, name="traffic_add_camera"),
    path("traffic/remove/", views.traffic_remove_camera_view, name="traffic_remove_camera"),

    # Preferences, Quick Apps, Push, API Keys
    path("preferences/theme/", views.toggle_theme_view, name="toggle_theme"),
    path("preferences/widgets/", views.update_widgets_view, name="update_widgets"),
    path("preferences/quick-apps/add/", views.quick_app_add_view, name="quick_app_add"),
    path("preferences/quick-apps/delete/", views.quick_app_delete_view, name="quick_app_delete"),
    path("preferences/mealie/", views.update_mealie_token_view, name="update_mealie_token"),
    path("preferences/ai-scanner/", views.update_ai_scanner_view, name="update_ai_scanner"),
    path("preferences/notifications/", views.update_notifications_view, name="update_notifications"),
    path("preferences/notifications/test/", views.test_notification_view, name="test_notification"),
    path("preferences/api-keys/create/", views.create_api_key_view, name="create_api_key"),
    path("preferences/api-keys/<int:key_id>/revoke/", views.revoke_api_key_view, name="revoke_api_key"),
]
