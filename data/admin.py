from django.contrib import admin
from django.db import transaction
from .models import *
from .provider_status import DATAPLUG_MANAGED_ORDER_FIELDS, is_dataplug
# Register your models here.

admin.site.register(DataPackage)
admin.site.register(PackagePricing)
admin.site.register(PriceAuditLog)
admin.site.register(Recipient)
admin.site.register(OrderStatusLog)
admin.site.register(DataServiceProvider)
admin.site.register(NetworkProviderConfig)
admin.site.register(UtilityProviderConfig)
admin.site.register(UtilityOrder)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    readonly_fields = ('provider_response', 'delivery_details')

    def get_readonly_fields(self, request, obj=None):
        if obj and is_dataplug(obj.provider):
            return DATAPLUG_MANAGED_ORDER_FIELDS
        return super().get_readonly_fields(request, obj)

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=obj.pk)
            readonly = self.get_readonly_fields(request, locked)
            changed_fields = [name for name in form.changed_data if name not in readonly]
            if changed_fields:
                obj.save(update_fields=[*changed_fields, 'updated_at'])
