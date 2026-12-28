import csv
import time
from pathlib import Path
from uuid import uuid4
from django.conf import settings
from django.http import FileResponse, Http404
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db.models import Case, Q, Count, F, Func, IntegerField, OuterRef, Subquery, Value, When, DateField, ExpressionWrapper
from django.db.models.functions import Coalesce, NullIf, TruncDate
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from .models import (
    Correspondence, AuditLog, Attachment, Action, Notification,
    get_all_branch_names, get_branch_color_map,
    get_prefetch_first_action, get_prefetch_latest_action, notify_users,
    non_working_day_count_subquery,
)
from .importer import (
    PREVIEW_LIMIT, ImportError_, flag_duplicates, import_records, parse_rows,
    rows_from_path, rows_from_stream,
)
from .forms import CorrespondenceForm, AttachmentForm, ActionForm, CollectionRecordForm, RegisterImportForm


class DateDifferenceDays(Func):
    arity = 2
    output_field = IntegerField()

    def as_sqlite(self, compiler, connection, **extra_context):
        end_sql, end_params = compiler.compile(self.source_expressions[0])
        start_sql, start_params = compiler.compile(self.source_expressions[1])
        return f"CAST(julianday({end_sql}) - julianday({start_sql}) AS INTEGER)", [*end_params, *start_params]

    def as_postgresql(self, compiler, connection, **extra_context):
        end_sql, end_params = compiler.compile(self.source_expressions[0])
        start_sql, start_params = compiler.compile(self.source_expressions[1])
        return f"({end_sql} - {start_sql})", [*end_params, *start_params]


@login_required
def dashboard(request):
    qs = Correspondence.objects.all()
    context = {
        "total": qs.count(),
        "incoming": qs.filter(direction="IN").count(),
        "outgoing": qs.filter(direction="OUT").count(),
        "recent": qs[:8],
        "with_attachments": qs.annotate(n=Count("attachments")).filter(n__gt=0).count(),
    }
    return render(request, "registry/dashboard.html", context)

LIST_SORT_FIELDS = {
    "reference_id": "reference_id",
    "date_received_sent": "date_received_sent",
    "from_addressee": "from_addressee",
    "to_addressee": "to_addressee",
    "sender": "sender",
    "recipient": "recipient",
    "description": "description",
    "latest_action_text": "sort_action_text",
    "current_status": "sort_status",
    "turnaround": "sort_turnaround",
}

@login_required
def correspondence_list(request):
    qs = Correspondence.objects.all()
    today = timezone.localdate()
    q = request.GET.get("q", "").strip()
    start = request.GET.get("start", "")
    end = request.GET.get("end", "")
    branch = request.GET.get("branch", "").strip()
    sort = request.GET.get("sort", "")
    sort_dir = request.GET.get("sort_dir", "asc")
    if sort_dir not in ("asc", "desc"):
        sort_dir = "asc"
    if q:
        qs = qs.filter(
            Q(reference_id__icontains=q) | Q(sender__icontains=q) |
            Q(recipient__icontains=q) | Q(from_addressee__icontains=q) |
            Q(to_addressee__icontains=q) | Q(copy_to_thru__icontains=q) |
            Q(description__icontains=q) | Q(external_reference__icontains=q) |
            Q(supervisor_directives__icontains=q) | Q(received_collected_by__icontains=q)
        )
    if start: qs = qs.filter(date_received_sent__gte=start)
    if end: qs = qs.filter(date_received_sent__lte=end)
    if branch:
        qs = qs.filter(Q(sender_branch__iexact=branch) | Q(recipient_branch__iexact=branch))

    latest_action = Action.objects.filter(correspondence=OuterRef("pk")).order_by("-action_date", "-id")
    first_addressing_action = (
        Action.objects.filter(correspondence=OuterRef("pk"))
        .exclude(status="").exclude(status__iexact=Correspondence.NOT_ADDRESSED)
        .order_by("action_date", "id")
    )
    qs = qs.annotate(
        sort_action_text=Subquery(latest_action.values("action_text")[:1]),
        sort_status=Coalesce(
            NullIf(Subquery(latest_action.values("status")[:1]), Value("")),
            Value(Correspondence.NOT_ADDRESSED),
        ),
        first_addressed_date=Subquery(first_addressing_action.values("action_date")[:1], output_field=DateField()),
        registered_on_date=Coalesce(F("date_received_sent"), TruncDate("created_at"), output_field=DateField()),
        turnaround_end_date=Coalesce(
            F("first_addressed_date"),
            Value(today, output_field=DateField()),
            output_field=DateField(),
        ),
        non_working_day_count=Coalesce(
            non_working_day_count_subquery("registered_on_date", "turnaround_end_date"),
            Value(0),
        ),
        sort_turnaround=Case(
            When(first_addressed_date__isnull=True, then=Value(None, output_field=IntegerField())),
            When(first_addressed_date__lt=F("registered_on_date"), then=Value(0)),
            default=ExpressionWrapper(
                DateDifferenceDays(F("first_addressed_date"), F("registered_on_date"))
                - F("non_working_day_count"),
                output_field=IntegerField(),
            ),
            output_field=IntegerField(),
        ),
    )

    order_field = LIST_SORT_FIELDS.get(sort)
    if order_field and sort != "turnaround":
        qs = qs.order_by(order_field if sort_dir == "asc" else f"-{order_field}", "-date_received_sent", "-id")

    qs = qs.prefetch_related(get_prefetch_latest_action(), get_prefetch_first_action())
    if sort == "turnaround":
        items = list(qs)
        addressed = [item for item in items if item.turnaround_days is not None]
        not_addressed = [item for item in items if item.turnaround_days is None]
        addressed.sort(
            key=lambda item: item.turnaround_days,
            reverse=(sort_dir == "desc"),
        )
        ordered_items = addressed + not_addressed if sort_dir == "desc" else not_addressed + addressed
        page = Paginator(ordered_items, 25).get_page(request.GET.get("page"))
    else:
        page = Paginator(qs, 25).get_page(request.GET.get("page"))

    base_params = {"q": q, "start": start, "end": end, "branch": branch}
    sort_links = {}
    for key in LIST_SORT_FIELDS:
        next_dir = "desc" if sort == key and sort_dir == "asc" else "asc"
        params = {**base_params, "sort": key, "sort_dir": next_dir}
        sort_links[key] = "?" + urlencode({k: v for k, v in params.items() if v})
    pager_qs = urlencode({k: v for k, v in {**base_params, "sort": sort, "sort_dir": sort_dir}.items() if v})

    return render(request, "registry/list.html", {
        "page": page, "q": q, "start": start, "end": end, "branch": branch,
        "branch_choices": get_all_branch_names(), "branch_colors": get_branch_color_map(),
        "sort": sort, "sort_dir": sort_dir,
        "sort_links": sort_links, "pager_qs": pager_qs,
    })

@login_required
def correspondence_detail(request, pk):
    item = get_object_or_404(Correspondence.objects.prefetch_related(get_prefetch_latest_action(), get_prefetch_first_action()), pk=pk)
    return render(request, "registry/detail.html", {
        "item": item, "attachment_form": AttachmentForm(), "action_form": ActionForm(),
        "collection_form": CollectionRecordForm(), "branch_colors": get_branch_color_map(),
    })

@login_required
@permission_required("registry.add_correspondence", raise_exception=True)
def correspondence_create(request):
    form = CorrespondenceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False); item.created_by = request.user; item.save()
        AuditLog.objects.create(user=request.user, correspondence=item, event="Created", details="Correspondence registered")
        notify_users(f"{item.reference_id} was registered by {request.user.get_username()}.", correspondence=item, actor=request.user)
        messages.success(request, "Correspondence registered.")
        return redirect("correspondence_detail", pk=item.pk)
    return render(request, "registry/form.html", {"form": form, "title": "Register correspondence"})

@login_required
@permission_required("registry.change_correspondence", raise_exception=True)
def correspondence_edit(request, pk):
    item = get_object_or_404(Correspondence, pk=pk)
    form = CorrespondenceForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        form.save()
        AuditLog.objects.create(user=request.user, correspondence=item, event="Updated", details="Correspondence record updated")
        notify_users(f"{item.reference_id} was updated by {request.user.get_username()}.", correspondence=item, actor=request.user)
        messages.success(request, "Record updated.")
        return redirect("correspondence_detail", pk=item.pk)
    return render(request, "registry/form.html", {"form": form, "title": "Edit correspondence"})

@login_required
@permission_required("registry.add_correspondence", raise_exception=True)
def correspondence_duplicate(request, pk):
    source = get_object_or_404(Correspondence, pk=pk)
    if request.method == "POST":
        form = CorrespondenceForm(request.POST)
        if form.is_valid():
            item = form.save(commit=False)
            item.pk = None  # ensure a brand-new row, not an update to the source
            item.created_by = request.user
            item.save()
            AuditLog.objects.create(
                user=request.user, correspondence=item, event="Created",
                details=f"Duplicated from {source.reference_id}",
            )
            notify_users(f"{item.reference_id} was registered by {request.user.get_username()} (duplicated from {source.reference_id}).", correspondence=item, actor=request.user)
            messages.success(request, f"Duplicated {source.reference_id} as {item.reference_id}.")
            return redirect("correspondence_detail", pk=item.pk)
    else:
        # Copy the source record's data as initial values for a new, unsaved
        # record. Pass instance=source so the form includes unmanaged (legacy)
        # branch and position values in the dropdown choices. The form's own
        # field list already excludes reference_id, created_by, created_at,
        # updated_at and original_row, so those are regenerated fresh rather
        # than copied from the source.
        form = CorrespondenceForm(instance=source)
    return render(request, "registry/form.html", {
        "form": form,
        "title": f"Duplicate {source.reference_id}",
        "subtitle": "Review and edit the copied details, then save to create a new record.",
    })

@login_required
@permission_required("registry.delete_correspondence", raise_exception=True)
def correspondence_delete(request, pk):
    item = get_object_or_404(Correspondence, pk=pk)
    if request.method == "POST":
        reference_id = item.reference_id
        # Delete attachment files from storage before deleting the correspondence
        for attachment in item.attachments.all():
            attachment.file.delete(save=False)
        AuditLog.objects.create(
            user=request.user, correspondence=item, event="Deleted",
            details=f"Correspondence {reference_id} deleted",
        )
        notify_users(f"{reference_id} was deleted from the register by {request.user.get_username()}.", actor=request.user)
        item.delete()
        messages.success(request, f"{reference_id} has been deleted.")
        return redirect("correspondence_list")
    return render(request, "registry/confirm_delete.html", {"item": item})

@login_required
@permission_required("registry.add_attachment", raise_exception=True)
def attachment_upload(request, pk):
    item = get_object_or_404(Correspondence, pk=pk)
    form = AttachmentForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False); obj.correspondence = item; obj.uploaded_by = request.user; obj.save()
        AuditLog.objects.create(user=request.user, correspondence=item, event="Attachment uploaded", details=obj.original_filename)
        notify_users(f"A new attachment was added to {item.reference_id} by {request.user.get_username()}.", correspondence=item, actor=request.user)
        messages.success(request, "Attachment uploaded.")
    return redirect("correspondence_detail", pk=pk)

@login_required
@permission_required("registry.add_action", raise_exception=True)
def action_add(request, pk):
    item = get_object_or_404(Correspondence, pk=pk)
    form = ActionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False); obj.correspondence = item; obj.entered_by = request.user; obj.save()
        AuditLog.objects.create(user=request.user, correspondence=item, event="Action added", details=obj.action_text[:250])
        notify_users(f"A new action was added to {item.reference_id} by {request.user.get_username()}.", correspondence=item, actor=request.user)
    return redirect("correspondence_detail", pk=pk)

@login_required
@permission_required("registry.change_action", raise_exception=True)
def action_edit(request, pk):
    obj = get_object_or_404(Action, pk=pk)
    form = ActionForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        AuditLog.objects.create(user=request.user, correspondence=obj.correspondence, event="Action updated", details=f"{obj.status}: {obj.action_text[:250]}")
        notify_users(f"An action on {obj.correspondence.reference_id} was updated by {request.user.get_username()}.", correspondence=obj.correspondence, actor=request.user)
        messages.success(request, "Action updated.")
        return redirect("correspondence_detail", pk=obj.correspondence_id)
    return render(request, "registry/form_action.html", {"form": form, "title": "Edit action", "correspondence": obj.correspondence})

@login_required
@permission_required("registry.add_collectionrecord", raise_exception=True)
def collection_add(request, pk):
    item = get_object_or_404(Correspondence, pk=pk)
    form = CollectionRecordForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False); obj.correspondence = item; obj.recorded_by = request.user; obj.save()
        AuditLog.objects.create(user=request.user, correspondence=item, event="Collection recorded", details=f"{obj.collected_by} — {obj.collection_date}")
        notify_users(f"A collection was recorded for {item.reference_id} by {request.user.get_username()}.", correspondence=item, actor=request.user)
    return redirect("correspondence_detail", pk=pk)

@login_required
@permission_required("registry.export_correspondence", raise_exception=True)
def export_csv(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="correspondence-export.csv"'
    writer = csv.writer(response)
    writer.writerow(["System ID", "Direction", "Origin", "Date Received/Sent", "Date of Document", "From (Delivery)", "To (Delivery)", "From", "To", "Copy To/Thru", "Description", "Lab/Ref/Voucher/Invoice", "Supervisor Directives", "Received/Collected By", "Date Received/Collected", "Further Comments", "Status", "Turnaround (days)"])
    first_addressing_action = (
        Action.objects.filter(correspondence=OuterRef("pk"))
        .exclude(status="").exclude(status__iexact=Correspondence.NOT_ADDRESSED)
        .order_by("action_date", "id")
    )
    rows = Correspondence.objects.annotate(
        first_addressed_date=Subquery(first_addressing_action.values("action_date")[:1], output_field=DateField()),
        registered_on_date=Coalesce(F("date_received_sent"), TruncDate("created_at"), output_field=DateField()),
    ).annotate(
        non_working_day_count=Coalesce(
            non_working_day_count_subquery("registered_on_date", "first_addressed_date"),
            Value(0),
        ),
    ).prefetch_related(get_prefetch_latest_action(), get_prefetch_first_action())
    for x in rows:
        writer.writerow([x.reference_id, x.get_direction_display(), x.get_origin_display(), x.date_received_sent, x.date_of_document, x.sender, x.recipient, x.from_addressee, x.to_addressee, x.copy_to_thru, x.description, x.external_reference, x.supervisor_directives, x.received_collected_by, x.date_received_collected, x.further_comments, x.current_status, x.turnaround_days if x.turnaround_days is not None else ""])
    return response

@login_required
def attachment_download(request, attachment_id):
    attachment = get_object_or_404(Attachment, pk=attachment_id)
    try:
        attachment.file.open("rb")
        file_handle = attachment.file.file
    except (FileNotFoundError, OSError):
        raise Http404("Attachment not found")
    response = FileResponse(file_handle, as_attachment=True, filename=attachment.original_filename or Path(attachment.file.name).name)
    return response

# ------------------------------------------------------------------ importing
IMPORT_SESSION_KEY = "pending_register_import"


def _staging_dir():
    path = Path(settings.MEDIA_ROOT) / "import_staging"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stage_upload(upload):
    """Save the upload so the confirm step does not need a second upload."""
    token = f"{uuid4().hex}{Path(upload.name).suffix.lower()}"
    destination = _staging_dir() / token
    with destination.open("wb") as handle:
        for chunk in upload.chunks():
            handle.write(chunk)
    return token


def _staged_path(token):
    """Resolve a staged file token, refusing anything outside the staging dir."""
    if not token or "/" in token or "\\" in token or ".." in token:
        return None
    path = _staging_dir() / token
    return path if path.is_file() else None


def _discard_staged(request):
    pending = request.session.pop(IMPORT_SESSION_KEY, None)
    if not pending:
        return
    path = _staged_path(pending.get("token"))
    if path:
        path.unlink(missing_ok=True)


def _cleanup_old_staging_files(max_age_seconds=86400):
    """Remove staging files older than max_age_seconds (default 24 hours)."""
    staging_dir = _staging_dir()
    current_time = time.time()
    for file_path in staging_dir.iterdir():
        if file_path.is_file():
            file_age = current_time - file_path.stat().st_mtime
            if file_age > max_age_seconds:
                file_path.unlink(missing_ok=True)


@login_required
@permission_required("registry.add_correspondence", raise_exception=True)
def register_import(request):
    """Upload a register file and preview what would be imported."""
    form = RegisterImportForm(request.POST or None, request.FILES or None)
    context = {"form": form}
    if request.method == "POST" and form.is_valid():
        if IMPORT_SESSION_KEY in request.session:
            form.add_error("file", "An import is already in progress. Please cancel or confirm it before uploading another file.")
            return render(request, "registry/import.html", context)
        _cleanup_old_staging_files()
        upload = form.cleaned_data["file"]
        try:
            parsed = parse_rows(rows_from_stream(upload, upload.name))
        except ImportError_ as exc:
            form.add_error("file", str(exc))
            return render(request, "registry/import.html", context)
        if not parsed.records:
            form.add_error("file", "No correspondence rows were found in this file.")
            return render(request, "registry/import.html", context)

        flag_duplicates(parsed)
        token = _stage_upload(upload)
        request.session[IMPORT_SESSION_KEY] = {
            "token": token,
            "filename": upload.name,
            "direction": form.cleaned_data["direction"],
            "skip_existing": form.cleaned_data["skip_existing"],
        }
        duplicates = sum(1 for r in parsed.records if r.duplicate)
        context.update({
            "preview": parsed.records[:PREVIEW_LIMIT],
            "preview_limit": PREVIEW_LIMIT,
            "parsed": parsed,
            "filename": upload.name,
            "duplicates": duplicates,
            "to_import": len(parsed.records) - (duplicates if form.cleaned_data["skip_existing"] else 0),
            "skip_existing": form.cleaned_data["skip_existing"],
            "direction_label": Correspondence.Direction(form.cleaned_data["direction"]).label,
            "warning_records": parsed.warning_records[:PREVIEW_LIMIT],
            "warning_count": len(parsed.warning_records),
        })
    return render(request, "registry/import.html", context)


@login_required
@permission_required("registry.add_correspondence", raise_exception=True)
def register_import_confirm(request):
    """Import the previously previewed file."""
    if request.method != "POST":
        return redirect("register_import")
    pending = request.session.get(IMPORT_SESSION_KEY)
    path = _staged_path(pending.get("token")) if pending else None
    if path is None:
        messages.error(request, "The uploaded file is no longer available. Please upload it again.")
        return redirect("register_import")
    if request.POST.get("action") == "cancel":
        _discard_staged(request)
        messages.info(request, "Import cancelled; nothing was changed.")
        return redirect("register_import")

    try:
        parsed = parse_rows(rows_from_path(path))
        result = import_records(
            parsed,
            user=request.user,
            direction=pending["direction"],
            skip_existing=pending["skip_existing"],
        )
    except ImportError_ as exc:
        messages.error(request, str(exc))
        _discard_staged(request)
        return redirect("register_import")

    AuditLog.objects.create(
        user=request.user,
        event="Register imported",
        details=f"{pending['filename']}: {result.summary}",
    )
    _discard_staged(request)
    messages.success(
        request,
        f"Imported {result.created} record(s) from {pending['filename']}. "
        f"Skipped {result.skipped} duplicate(s).",
    )
    return redirect("correspondence_list")


# --------------------------------------------------------------- notifications

@login_required
def notification_list(request):
    qs = request.user.notifications.all()
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "registry/notifications.html", {"page": page})


@login_required
def notification_mark_read(request, pk):
    notification = get_object_or_404(request.user.notifications, pk=pk)
    if request.method == "POST" and not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=["is_read"])
    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("notification_list")


@login_required
def notification_mark_all_read(request):
    if request.method == "POST":
        request.user.notifications.filter(is_read=False).update(is_read=True)
    next_url = request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("notification_list")
