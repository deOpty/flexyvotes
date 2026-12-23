from django.contrib import admin

from .models import BlocklistEntry, FraudEvent, FraudSettings


@admin.register(FraudEvent)
class FraudEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'kind', 'score', 'decision', 'status', 'event')
    list_filter = ('kind', 'decision', 'status')
    readonly_fields = [f.name for f in FraudEvent._meta.fields if f.name not in ('status', 'notes')]


@admin.register(BlocklistEntry)
class BlocklistEntryAdmin(admin.ModelAdmin):
    list_display = ('kind', 'value', 'reason', 'is_active', 'expires_at')
    list_filter = ('kind', 'is_active')


@admin.register(FraudSettings)
class FraudSettingsAdmin(admin.ModelAdmin):
    """Edited from the console (Fraud settings); shown here read-only for reference."""
    list_display = ('monitor_threshold', 'challenge_threshold', 'hold_threshold', 'flag_proxies', 'updated_by', 'updated_at')
    readonly_fields = [f.name for f in FraudSettings._meta.fields]

    def has_add_permission(self, request):
        return False
