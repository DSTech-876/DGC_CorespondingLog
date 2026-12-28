from datetime import timedelta

from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User

from .models import Correspondence, Attachment, Action, CollectionRecord, AuditLog, Notification, UserProfile, Branch, Position, ActionDirective, ActionStatus, NonWorkingDay
from .roles import apply_role

class AttachmentInline(admin.TabularInline):
    model = Attachment
    extra = 0
class ActionInline(admin.TabularInline):
    model = Action
    extra = 0
    fields = ("action_text", "comment", "action_date", "status")
class CollectionInline(admin.TabularInline):
    model = CollectionRecord
    extra = 0

@admin.register(Correspondence)
class CorrespondenceAdmin(admin.ModelAdmin):
    list_display = ("reference_id", "direction", "origin", "date_received_sent", "sender", "recipient", "description")
    list_filter = ("direction", "origin", "date_received_sent")
    search_fields = ("reference_id", "sender", "recipient", "from_addressee", "to_addressee", "description", "external_reference")
    inlines = [AttachmentInline, ActionInline, CollectionInline]
    readonly_fields = ("reference_id", "created_at", "updated_at")

@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "user", "event", "correspondence")
    readonly_fields = ("user", "correspondence", "event", "details", "created_at")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("created_at", "recipient", "message", "is_read", "correspondence")
    list_filter = ("is_read",)
    readonly_fields = ("recipient", "correspondence", "message", "created_at")


@admin.register(Branch)
class BranchAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name",)


@admin.register(Position)
class PositionAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name",)


@admin.register(ActionDirective)
class ActionDirectiveAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name",)


@admin.register(ActionStatus)
class ActionStatusAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order")
    list_editable = ("sort_order",)
    search_fields = ("name",)


class NonWorkingDayAdminForm(forms.ModelForm):
    end_date = forms.DateField(
        required=False,
        label="End date",
        help_text="Leave blank for a single day. The end date is included.",
        widget=admin.widgets.AdminDateWidget,
    )

    class Meta:
        model = NonWorkingDay
        fields = ("date", "name")
        labels = {"date": "Start date"}

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("date")
        end_date = cleaned_data.get("end_date") or start_date

        if start_date and end_date:
            if end_date < start_date:
                self.add_error("end_date", "The end date must be on or after the start date.")
            else:
                existing_days = NonWorkingDay.objects.filter(date__range=(start_date, end_date))
                if self.instance.pk:
                    existing_days = existing_days.exclude(pk=self.instance.pk)
                if existing_days.exists():
                    self.add_error("date", "A non-working day already exists within this date range.")
        return cleaned_data


@admin.register(NonWorkingDay)
class NonWorkingDayAdmin(admin.ModelAdmin):
    form = NonWorkingDayAdminForm
    list_display = ("date", "name")
    list_filter = ("date",)
    date_hierarchy = "date"
    search_fields = ("name",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        end_date = form.cleaned_data.get("end_date") or obj.date
        NonWorkingDay.objects.bulk_create(
            NonWorkingDay(date=obj.date + timedelta(days=offset), name=obj.name)
            for offset in range(1, (end_date - obj.date).days + 1)
        )


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    extra = 0
    fields = ("role", "job_title", "phone", "must_change_password", "password_changed_at")
    readonly_fields = ("password_changed_at",)

    def save_model(self, request, obj, form, change):
        """Save profile and re-apply role to ensure permissions are synced."""
        super().save_model(request, obj, form, change)
        # Re-apply the role to ensure permissions are synchronized with ROLE_GROUPS
        if obj.user:
            apply_role(obj.user, obj.role)


class UserAdmin(BaseUserAdmin):
    """Shows registry role and profile fields alongside the standard user form."""

    inlines = [UserProfileInline]
    list_display = ("username", "email", "first_name", "last_name", "registry_role", "is_active", "is_superuser")
    list_select_related = ("profile",)

    @admin.display(description="Registry role", ordering="profile__role")
    def registry_role(self, obj):
        profile = getattr(obj, "profile", None)
        return profile.get_role_display() if profile else "—"


admin.site.unregister(User)
admin.site.register(User, UserAdmin)
