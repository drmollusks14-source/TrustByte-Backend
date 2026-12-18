from django.contrib import admin
from .models import User, AgentProfile,Transaction, Wallet,Notice

# Register your models here.
admin.site.register(User)
admin.site.register(AgentProfile)
admin.site.register(Transaction)
admin.site.register(Wallet)
admin.site.register(Notice)