from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Count, IntegerField, OuterRef, Subquery, Prefetch
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone


class UserProfile(models.Model):
    """Per-account settings the register needs on top of ``auth.User``."""

    class Role(models.TextChoices):
        VIEWER = "viewer", "Viewer"
        OFFICER = "officer", "Records officer"
        ADMIN = "admin", "Administrator"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.OFFICER)
    job_title = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    must_change_password = models.BooleanField(
        default=False,
        help_text="Forces the user to choose a new password at next sign in.",
    )
    password_changed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile for {self.user}"


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def ensure_user_profile(sender, instance, created, **kwargs):
    """Give every new account a profile and its default role permissions."""
    if not created:
        return
    from .roles import get_role_group  # imported late: roles imports this module

    role = UserProfile.Role.ADMIN if instance.is_superuser else UserProfile.Role.OFFICER
    UserProfile.objects.get_or_create(user=instance, defaults={"role": role})
    instance.groups.add(get_role_group(role))


class Correspondence(models.Model):
    class Direction(models.TextChoices):
        INCOMING = "IN", "Incoming"
        OUTGOING = "OUT", "Outgoing"
        OTHER = "OTHER", "Other / Not specified"

    class Origin(models.TextChoices):
        INTERNAL = "INTERNAL", "Internal"
        EXTERNAL = "EXTERNAL", "External"
        OTHER = "OTHER", "Other"

    reference_id = models.CharField(max_length=30, unique=True, blank=True)
    direction = models.CharField(max_length=5, choices=Direction.choices, default=Direction.OTHER)
    origin = models.CharField(max_length=10, choices=Origin.choices, default=Origin.OTHER)
    origin_external_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Name of the external person/organisation, when origin is External.",
    )
    date_received_sent = models.DateField(null=True, blank=True, db_index=True)
    date_of_document = models.DateField(null=True, blank=True)
    sender = models.TextField(blank=True)
    sender_branch = models.CharField(max_length=255, blank=True)
    sender_position = models.CharField(max_length=255, blank=True)
    recipient = models.TextField(blank=True)
    recipient_branch = models.CharField(max_length=255, blank=True)
    recipient_position = models.CharField(max_length=255, blank=True)
    from_addressee = models.TextField(
        blank=True,
        help_text="From — as stated on the letter/document itself, separate from the delivery sender above.",
    )
    to_addressee = models.TextField(
        blank=True,
        help_text="To — as stated on the letter/document itself, separate from the delivery recipient above.",
    )
    copy_to_thru = models.TextField(blank=True)
    description = models.TextField(blank=True, db_index=True)
    external_reference = models.TextField(blank=True, help_text="Lab #, Ref #, Voucher #, Invoice #, etc.")
    supervisor_directives = models.TextField(blank=True)
    received_collected_by = models.TextField(blank=True)
    date_received_collected = models.DateField(null=True, blank=True)
    further_comments = models.TextField(blank=True)
    original_row = models.JSONField(default=dict, blank=True, help_text="Preserves source spreadsheet values during migration.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="created_correspondence")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date_received_sent", "-id"]
        permissions = [
            ("view_sensitive_correspondence", "Can view sensitive correspondence"),
            ("export_correspondence", "Can export correspondence"),
        ]

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new and not self.reference_id:
            self.reference_id = f"COR-{self.created_at:%Y}-{self.pk:06d}"
            super().save(update_fields=["reference_id"])

    def __str__(self):
        return f"{self.reference_id or 'Unnumbered'} — {self.description[:70]}"

    NOT_ADDRESSED = "Not Addressed"

    def _latest_action(self):
        """Latest action, using prefetched_latest_action when available."""
        if hasattr(self, "prefetched_latest_action"):
            actions = self.prefetched_latest_action
            return actions[0] if actions else None
        return self.actions.first()  # Action.Meta orders by -action_date, -id

    @property
    def current_status(self):
        """Overall status shown in the register: the latest action's status,
        or "Not Addressed" when no action has been logged yet."""
        latest_action = self._latest_action()
        if latest_action is None or not latest_action.status:
            return self.NOT_ADDRESSED
        return latest_action.status

    @property
    def registered_on(self):
        """Date the item entered the register: date received/sent, falling
        back to the date the record was created."""
        if self.date_received_sent:
            return self.date_received_sent
        return timezone.localdate(self.created_at) if self.created_at else None

    @property
    def first_addressed_action(self):
        """Earliest action that moved the item out of "Not Addressed".

        Uses prefetched_first_action if available (see get_prefetch_first_action)."""
        if hasattr(self, "prefetched_first_action"):
            actions = self.prefetched_first_action
            return actions[0] if actions else None
        return addressing_actions(self.actions.all()).first()

    @property
    def turnaround_days(self):
        """Days from registration until the status first changed from
        "Not Addressed" to any other status, excluding weekends and configured
        non-working days; None while still not addressed."""
        action = self.first_addressed_action
        start = self.registered_on
        if action is None or start is None:
            return None
        return calculate_elapsed_working_days(start, action.action_date)

    @property
    def days_outstanding(self):
        """Working days waiting while still "Not Addressed", excluding weekends."""
        start = self.registered_on
        if self.first_addressed_action is not None or start is None:
            return None
        end = timezone.localdate()
        return calculate_elapsed_working_days(start, end)

    @property
    def latest_action_text(self):
        """Text of the most recent action/directive, for the register column.

        Uses prefetched_latest_action if available (via prefetch_related_objects),
        otherwise queries the database."""
        latest_action = self._latest_action()
        return latest_action.action_text if latest_action else ""

    @property
    def collection_history(self):
        """Entries for the detail page's "Collection history" panel.

        Returns the explicit CollectionRecord entries when there are any.
        Otherwise, falls back to the collector info captured on the register
        itself (received_collected_by / date_received_collected) — this
        covers correspondence that already has that data (e.g. imported
        before a stand-alone collection record was ever logged) so it still
        shows up here without needing to be re-entered.
        """
        records = list(self.collection_records.all())
        if not records and self.received_collected_by:
            records.append({
                "collected_by": self.received_collected_by,
                "collection_date": self.date_received_collected,
                "notes": "",
                "from_register": True,
            })
        return records

class Branch(models.Model):
    """Admin-managed list of branches offered in the From/To branch dropdowns."""

    name = models.CharField(max_length=255, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class NonWorkingDay(models.Model):
    """A date excluded from correspondence turnaround calculations."""

    date = models.DateField(unique=True)
    name = models.CharField(max_length=100, blank=True, help_text="Optional description, such as a public holiday.")

    class Meta:
        ordering = ["date"]
        verbose_name = "non-working day"
        verbose_name_plural = "non-working days"

    def __str__(self):
        return f"{self.date} — {self.name}" if self.name else str(self.date)


def count_non_working_days(start_date, end_date):
    """Count configured non-working dates after start_date through end_date."""
    if end_date <= start_date:
        return 0
    return NonWorkingDay.objects.filter(date__gt=start_date, date__lte=end_date).count()


def calculate_elapsed_working_days(start_date, end_date):
    """Count elapsed working days, excluding weekends and configured holidays.

    The registration date is not counted. Dates after the start date and through
    the end date are counted, matching the turnaround display convention.
    """
    if start_date is None or end_date is None or end_date <= start_date:
        return 0

    non_working_dates = set(
        NonWorkingDay.objects.filter(
            date__gt=start_date,
            date__lte=end_date,
        ).values_list("date", flat=True)
    )
    working_days = 0
    current = start_date + timedelta(days=1)
    while current <= end_date:
        if current.weekday() < 5 and current not in non_working_dates:
            working_days += 1
        current += timedelta(days=1)
    return working_days


def non_working_day_count_subquery(start_date_ref, end_date_ref):
    """Return a correlated count for a queryset with date fields to reference."""
    return Subquery(
        NonWorkingDay.objects.filter(
            date__gt=OuterRef(start_date_ref),
            date__lte=OuterRef(end_date_ref),
        )
        .order_by()
        .values(group=OuterRef("pk"))
        .annotate(total=Count("pk"))
        .values("total")[:1],
        output_field=IntegerField(),
    )


def get_all_branch_names():
    """Return every distinct branch name in use, admin-managed or legacy free-text.

    Combines the admin-managed Branch list with any sender_branch/recipient_branch
    values recorded on Correspondence rows (including ones no longer in the
    managed list), de-duplicated case-insensitively and sorted for display.
    """
    names = set(Branch.objects.values_list("name", flat=True))
    names |= set(Correspondence.objects.exclude(sender_branch="").values_list("sender_branch", flat=True))
    names |= set(Correspondence.objects.exclude(recipient_branch="").values_list("recipient_branch", flat=True))
    seen_lower = {}
    for name in names:
        name = (name or "").strip()
        if not name:
            continue
        seen_lower.setdefault(name.lower(), name)
    return sorted(seen_lower.values(), key=str.lower)


def get_branch_color_map():
    """Assign every known branch a distinct, stable hue.

    Branches are ordered alphabetically and spread around the color wheel using
    the golden angle (~137.5deg) so that, unlike a hash-based scheme, two
    different branches never collide on the same color regardless of how many
    branches exist.
    """
    colors = {}
    for index, name in enumerate(get_all_branch_names()):
        hue = round((index * 137.508) % 360)
        colors[name.lower()] = hue
    return colors


class Position(models.Model):
    """Admin-managed list of positions offered in the From/To position dropdowns."""

    name = models.CharField(max_length=255, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ActionDirective(models.Model):
    """Admin-managed list of action/directive texts offered in the Actions & directives dropdown."""

    name = models.CharField(max_length=255, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ActionStatus(models.Model):
    """Admin-managed list of statuses offered in the action Status dropdown."""

    name = models.CharField(max_length=100, unique=True)
    sort_order = models.PositiveIntegerField(default=0, help_text="Lower numbers are listed first.")

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "action statuses"

    def __str__(self):
        return self.name


class Attachment(models.Model):
    correspondence = models.ForeignKey(Correspondence, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to="correspondence/%Y/%m/")
    original_filename = models.CharField(max_length=255, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    notes = models.CharField(max_length=500, blank=True)

    def save(self, *args, **kwargs):
        if self.file and not self.original_filename:
            self.original_filename = self.file.name.rsplit("/", 1)[-1]
        super().save(*args, **kwargs)

class Action(models.Model):
    class Status(models.TextChoices):
        """Built-in statuses, seeded into ActionStatus; admins can add more."""
        OPEN = "Open", "Open"
        PENDING = "Pending", "Pending"
        COMPLETED = "Completed", "Completed"
        CLOSED = "Closed", "Closed"

    correspondence = models.ForeignKey(Correspondence, on_delete=models.CASCADE, related_name="actions")
    action_text = models.TextField()
    comment = models.TextField(blank=True, help_text="Additional notes about this action/directive.")
    action_date = models.DateField(default=timezone.localdate)
    status = models.CharField(max_length=100, default=Status.OPEN, help_text="Chosen from the admin-managed ActionStatus list.")
    entered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    archived_from_to_data = models.JSONField(default=dict, blank=True, help_text="Preserves from_name, from_branch, from_position, to_branch, to_position, assigned_to after removal from the model.")
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ["-action_date", "-id"]

class CollectionRecord(models.Model):
    correspondence = models.ForeignKey(Correspondence, on_delete=models.CASCADE, related_name="collection_records")
    collected_by = models.TextField()
    collection_date = models.DateField(default=timezone.localdate)
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

class AuditLog(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    correspondence = models.ForeignKey(Correspondence, null=True, on_delete=models.SET_NULL)
    event = models.CharField(max_length=100)
    details = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ["-created_at"]


class Notification(models.Model):
    """An in-app notice telling a user about a change to a correspondence record."""

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    correspondence = models.ForeignKey(Correspondence, null=True, on_delete=models.SET_NULL, related_name="notifications")
    message = models.CharField(max_length=255)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.message


def notify_users(message, correspondence=None, actor=None):
    """Create a Notification for every active user except ``actor``.

    Used alongside AuditLog entries so users see, inside the app, when a
    correspondence record they care about has changed.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    recipients = User.objects.filter(is_active=True)
    if actor is not None:
        recipients = recipients.exclude(pk=actor.pk)
    Notification.objects.bulk_create([
        Notification(recipient=user, correspondence=correspondence, message=message)
        for user in recipients
    ])


def addressing_actions(queryset):
    """Actions that count as addressing an item, earliest first."""
    return queryset.exclude(status="").exclude(
        status__iexact=Correspondence.NOT_ADDRESSED
    ).order_by("action_date", "id")


def get_prefetch_first_action():
    """Prefetch the earliest addressing action as prefetched_first_action."""
    return Prefetch(
        "actions",
        queryset=addressing_actions(Action.objects.all())[:1],
        to_attr="prefetched_first_action",
    )


def get_prefetch_latest_action():
    """Get a Prefetch object for the latest action of a Correspondence.
    
    Usage: Correspondence.objects.prefetch_related(get_prefetch_latest_action())
    
    Sets prefetched_latest_action on the correspondence instance.
    """
    return Prefetch(
        'actions',
        queryset=Action.objects.all()[:1],
        to_attr='prefetched_latest_action'
    )
