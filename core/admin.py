from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from core.models import (
    ApiKey,
    BudgetCategory,
    CalendarEvent,
    DashboardPreference,
    DebtAccount,
    GoogleCalendarConnection,
    GroceryPriceLog,
    Household,
    HouseholdMembership,
    NotificationLog,
    PushSubscription,
    RecurringBill,
    SavingsAccount,
    SinkingFund,
    Transaction,
    User,
    VapidConfig,
    Vehicle,
    VehicleMaintenanceEntry,
    VehicleMonthlyLog,
    WorkItem,
    WorkItemAttachment,
)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("username", "email", "is_approved", "is_staff", "theme_preference")
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Hearth", {"fields": ("oidc_sub", "is_approved", "avatar_color", "theme_preference", "quiet_hours_start", "quiet_hours_end", "morning_brief_time", "discord_user_id")}),
    )


admin.site.register(Household)
admin.site.register(HouseholdMembership)
admin.site.register(DashboardPreference)
admin.site.register(WorkItem)
admin.site.register(WorkItemAttachment)
admin.site.register(BudgetCategory)
admin.site.register(SinkingFund)
admin.site.register(Transaction)
admin.site.register(RecurringBill)
admin.site.register(SavingsAccount)
admin.site.register(DebtAccount)
admin.site.register(Vehicle)
admin.site.register(VehicleMonthlyLog)
admin.site.register(VehicleMaintenanceEntry)
admin.site.register(GroceryPriceLog)
admin.site.register(GoogleCalendarConnection)
admin.site.register(CalendarEvent)
admin.site.register(PushSubscription)
admin.site.register(VapidConfig)
admin.site.register(NotificationLog)
admin.site.register(ApiKey)
