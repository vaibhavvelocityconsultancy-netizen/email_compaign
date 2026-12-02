from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from textwrap import wrap
from openpyxl import load_workbook
import xlrd

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.exceptions import ValidationError
from django.core.exceptions import ImproperlyConfigured
from django.forms import models
from django.shortcuts import get_object_or_404, render
from django.db.models import Count, Q
from django.db import IntegrityError, transaction
from django.views import View
from rest_framework.response import Response
from rest_framework import generics, viewsets, status

from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import BasePermission, IsAuthenticated

# Create your views here.

import csv
import hashlib
import hmac
import logging
import re
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.db.models.functions import TruncMonth
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
import json

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
import requests
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from accounts.mailgun_secrets import decrypt_mailgun_secret
from accounts.models import Tenant, TenantMailgunSettings

from campaigns.serializers import (
    BatchLeadSerializer,
    BatchSerializer,
    CitySerializer,
    CompanyContactSerializer,
    CustomLeadFieldSerializer,
    CompanySerializer,
    CountrySerializer,
    EmailCampaignSettingsSerializer,
    EmailSignatureSerializer,
    UnsubscribePageSettingsSerializer,
    MessageLogSerializer,
    SequenceSerializer,
    SequenceStepSerializer,
    StateSerializer,
    MessageTemplateSerializer,
    LeadSerializer,
    LeadCategorySerializer,
    OpportunityCreateSerializer,
    OpportunityModuleSerializer,
    QuotationSerializer,
    SalesOrderSerializer,
    FinalOfferUpdateSerializer,
    InboundReplySerializer,
    TaskSerializer,
)

from .models import (
    Batch,
    BatchLead,
    BackupRecord,
    Channel,
    City,
    CustomLeadField,
    Company,
    CompanyContact,
    Country,
    EmailCampaignSettings,
    EmailSignature,
    UnsubscribePageSettings,
    EmailSuppression,
    GmailMailbox,
    InboundReply,
    MessageLog,
    Opportunity,
    OpportunityModule,
    Quotation,
    QuotationItem,
    SalesOrder,
    Sequence,
    SequenceStep,
    State,
    MessageTemplate,
    Lead,
    LeadCategory,
    Task,
    TaskAttachment,
)
from campaigns.unsubscribe import (
    is_email_suppressed,
    record_unsubscribe,
    resolve_unsubscribe_token,
    sync_mailgun_suppression,
)
from campaigns.backup import (
    archive_and_delete_queryset,
    archive_before_delete,
    purge_expired_backups,
    restore_backup_group,
)
from campaigns.location_sync import (
    LocationSyncError,
    search_and_cache_countries,
    sync_cities,
    sync_states,
)


logger = logging.getLogger(__name__)
email_campaign_logger = logging.getLogger("email_campaign")


# ----------------------------- utility functions ----------------------

def _tenant_queryset(queryset, request, tenant_path="tenant"):
    tenant_id = getattr(request.user, "tenant_id", None)
    if not tenant_id:
        return queryset.none()
    return queryset.filter(**{f"{tenant_path}_id": tenant_id})


class TenantScopedViewSetMixin:
    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    def perform_create(self, serializer):
        serializer.save(tenant_id=self.request.user.tenant_id)

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(
            instance,
            self.request,
            module=instance._meta.verbose_name_plural.title(),
        )
        instance.delete()


def _campaign_actor_id(request):
    user = getattr(request, "user", None)
    return user.pk if user is not None and user.is_authenticated else "anonymous"


def _parse_import_date(value):
    value = (value or "").strip()
    if not value:
        return None

    parsed = parse_date(value)
    if parsed is not None:
        return parsed.isoformat()

    for date_format in ("%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, date_format).date().isoformat()
        except ValueError:
            continue
    return value


def _spreadsheet_cell_value(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "")


# ------------------------------------- masters ----------------------



class CountryViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = Country.objects.all()
    serializer_class = CountrySerializer

    def list(self, request, *args, **kwargs):
        search = request.query_params.get("search", "").strip()
        tenant_id = request.user.tenant_id
        if search and tenant_id:
            if len(search) < 2:
                return Response(
                    {"detail": "Enter at least 2 characters to search countries."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cached_exact_match = Country.objects.filter(
                tenant_id=tenant_id,
                name__iexact=search,
                is_active=True,
            ).first()
            if not cached_exact_match or len((cached_exact_match.code or "").strip()) != 2:
                try:
                    search_and_cache_countries(tenant_id, search)
                except LocationSyncError as exc:
                    return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        queryset = self.filter_queryset(self.get_queryset()).filter(is_active=True)
        if search:
            queryset = queryset.filter(name__icontains=search)
        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page if page is not None else queryset, many=True)
        return self.get_paginated_response(serializer.data) if page is not None else Response(serializer.data)

    @action(detail=True, methods=["get"])
    def states(self, request, pk=None):
        country = self.get_object()
        try:
            sync_states(country)
        except LocationSyncError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        queryset = State.objects.filter(tenant_id=request.user.tenant_id, country=country)
        serializer = StateSerializer(queryset.filter(is_active=True), many=True, context={"request": request})
        return Response(serializer.data)


class StateViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = State.objects.all()
    serializer_class = StateSerializer

    @action(detail=True, methods=["get"])
    def cities(self, request, pk=None):
        state = self.get_object()
        try:
            sync_cities(state)
        except LocationSyncError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        queryset = City.objects.filter(tenant_id=request.user.tenant_id, state=state)
        serializer = CitySerializer(queryset.filter(is_active=True), many=True, context={"request": request})
        return Response(serializer.data)


class CityViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = City.objects.all()
    serializer_class = CitySerializer


class CompanyListView(APIView):
    def get(self, request):
        companies = (
            _tenant_queryset(Company.objects.filter(is_active=True), request)
            .annotate(
                contacts_count=Count("contacts", filter=Q(contacts__is_active=True))
            )
            .order_by("name")
        )
        return Response(
            {
                "count": companies.count(),
                "results": CompanySerializer(companies, many=True).data,
            }
        )

    def post(self, request):
        serializer = CompanySerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        company = serializer.save(tenant_id=request.user.tenant_id)
        company.contacts_count = 0
        return Response(CompanySerializer(company).data, status=status.HTTP_201_CREATED)


class CompanyDetailView(generics.RetrieveUpdateAPIView):
    queryset = Company.objects.filter(is_active=True).annotate(
        contacts_count=Count("contacts", filter=Q(contacts__is_active=True))
    )
    serializer_class = CompanySerializer

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)


class CompanyContactListCreateView(APIView):
    def get(self, request, company_id):
        company = get_object_or_404(_tenant_queryset(Company.objects.all(), request), pk=company_id, is_active=True)
        contacts = company.contacts.filter(is_active=True).order_by(
            "-is_primary", "name"
        )
        return Response(CompanyContactSerializer(contacts, many=True).data)

    def post(self, request, company_id):
        company = get_object_or_404(_tenant_queryset(Company.objects.all(), request), pk=company_id, is_active=True)
        serializer = CompanyContactSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        return Response(
            CompanyContactSerializer(serializer.save(company=company)).data,
            status=status.HTTP_201_CREATED,
        )


class CompanyContactDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = CompanyContactSerializer

    def get_queryset(self):
        return _tenant_queryset(CompanyContact.objects.filter(
            company_id=self.kwargs["company_id"],
            company__is_active=True,
            is_active=True,
        ), self.request, "company__tenant")

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(
            instance,
            self.request,
            module="Companies",
            restore_fields=("is_active",),
        )
        instance.is_active = False
        instance.save(update_fields=["is_active"])

# task and activity views
def _task_queryset_for_user(user):
    queryset = (
        Task.objects.filter(is_deleted=False, tenant_id=user.tenant_id)
        .select_related("assigned_to", "created_by", "company", "parent_task")
        .prefetch_related("attachments", "recurring_instances")
    )
    if not (user.is_superuser or user.is_staff):
        queryset = queryset.filter(Q(assigned_to=user) | Q(created_by=user))
    return queryset


def _add_task_attachments(task, request):
    files = request.FILES.getlist("files")
    names = (
        request.data.getlist("file_names") if hasattr(request.data, "getlist") else []
    )
    for index, file in enumerate(files):
        TaskAttachment.objects.create(
            task=task,
            file=file,
            file_name=(
                names[index] if index < len(names) and names[index] else file.name
            ),
        )

# task and activity views
class TaskListCreateView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        tasks = _task_queryset_for_user(request.user)
        for field in ("module", "status", "reference_id"):
            value = request.query_params.get(field)
            if value:
                tasks = tasks.filter(**{field: value})
        assigned_to = request.query_params.get("assigned_to")
        if assigned_to:
            tasks = tasks.filter(assigned_to_id=assigned_to)
        return Response(
            TaskSerializer(tasks, many=True, context={"request": request}).data
        )

    def post(self, request):
        serializer = TaskSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        task = serializer.save(
            created_by=request.user,
            tenant_id=request.user.tenant_id,
        )
        _add_task_attachments(task, request)
        return Response(
            TaskSerializer(task, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class TaskDetailView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_object(self, request, pk):
        return get_object_or_404(_task_queryset_for_user(request.user), pk=pk)

    def get(self, request, pk):
        task = self.get_object(request, pk)
        return Response(TaskSerializer(task, context={"request": request}).data)

    def put(self, request, pk):
        return self._update(request, pk, partial=False)

    def patch(self, request, pk):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial):
        task = self.get_object(request, pk)
        serializer = TaskSerializer(
            task,
            data=request.data,
            partial=partial,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        previous_followup_date = task.followup_date
        previous_remarks = task.remarks
        followup_date_changed = (
            "followup_date" in serializer.validated_data
            and serializer.validated_data["followup_date"] != previous_followup_date
        )
        history = list(task.followup_history or [])
        task = serializer.save()
        if followup_date_changed:
            history.append(
                {
                    "id": len(history) + 1,
                    "followup_date": str(previous_followup_date or ""),
                    "remark": previous_remarks,
                    "updated_by": request.user.get_full_name()
                    or request.user.get_username(),
                    "timestamp": timezone.now().strftime("%d-%m-%Y %H:%M:%S"),
                }
            )
            task.followup_history = history
            task.save(update_fields=["followup_history", "updated_at"])
        _add_task_attachments(task, request)
        return Response(TaskSerializer(task, context={"request": request}).data)

    @transaction.atomic
    def delete(self, request, pk):
        task = self.get_object(request, pk)
        archive_before_delete(
            task,
            request,
            module="Tasks",
            restore_fields=("is_deleted",),
        )
        task.is_deleted = True
        task.save(update_fields=["is_deleted", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskOptionsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user_model = get_user_model()
        users = user_model.objects.filter(tenant_id=request.user.tenant_id, is_active=True).order_by(
            "first_name", "last_name"
        )
        companies = Company.objects.filter(tenant_id=request.user.tenant_id, is_active=True).order_by("name")
        return Response(
            {
                "modules": [
                    {"value": value, "label": label}
                    for value, label in Task.MODULE_CHOICES
                ],
                "priorities": [
                    {"value": value, "label": label}
                    for value, label in Task.PRIORITY_CHOICES
                ],
                "statuses": [
                    {"value": value, "label": label}
                    for value, label in Task.STATUS_CHOICES
                ],
                "repeat_frequencies": [
                    {"value": value, "label": label}
                    for value, label in Task.REPEAT_FREQUENCY_CHOICES
                ],
                "users": [
                    {
                        "value": user.pk,
                        "label": user.get_full_name() or user.get_username(),
                    }
                    for user in users
                ],
                "companies": [
                    {"value": company.pk, "label": company.name}
                    for company in companies
                ],
            }
        )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_task_dashboard(request):
    today = timezone.localdate()
    base_queryset = Task.objects.filter(
        tenant_id=request.user.tenant_id,
        is_deleted=False,
    )
    user = request.user
    role_code = getattr(getattr(user, "role", None), "code", None)
    can_view_all = (
        user.is_superuser or user.is_staff or role_code in {"superadmin", "manager"}
    )
    if not can_view_all:
        base_queryset = base_queryset.filter(Q(assigned_to=user) | Q(created_by=user))

    selected_user_id = request.query_params.get("user_id")
    if selected_user_id:
        try:
            selected_user_id = Task._meta.get_field("assigned_to").target_field.to_python(
                selected_user_id
            )
        except (TypeError, ValueError, ValidationError):
            return Response(
                {"error": "Invalid user_id"}, status=status.HTTP_400_BAD_REQUEST
            )
        base_queryset = base_queryset.filter(assigned_to_id=selected_user_id)

    return Response(
        {
            "total": base_queryset.count(),
            "by_status": list(
                base_queryset.values("status")
                .annotate(count=Count("id"))
                .order_by("status")
            ),
            "by_priority": list(
                base_queryset.values("priority")
                .annotate(count=Count("id"))
                .order_by("priority")
            ),
            "by_module": list(
                base_queryset.values("module")
                .annotate(count=Count("id"))
                .order_by("module")
            ),
            "in_progress": base_queryset.filter(status="IN_PROGRESS").count(),
            "pending": base_queryset.filter(status="PENDING").count(),
            "recurring": base_queryset.filter(is_recurring=True).count(),
            "overdue": base_queryset.filter(
                followup_date__lt=today, status__in=["PENDING", "IN_PROGRESS"]
            ).count(),
            "due_today": base_queryset.filter(followup_date=today).count(),
            "upcoming": base_queryset.filter(
                followup_date__gt=today, status__in=["PENDING", "IN_PROGRESS"]
            ).count(),
            "miscellaneous": base_queryset.filter(
                task_regarding__iexact="MISCELLANEOUS"
            )
            .exclude(status="COMPLETED")
            .count(),
            "completed": base_queryset.filter(status="COMPLETED").count(),
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_activities(request):
    today = timezone.localdate()
    next_week = today + timedelta(days=7)
    user = request.user
    role_code = getattr(getattr(user, "role", None), "code", None)
    can_view_all = (
        user.is_superuser or user.is_staff or role_code in {"superadmin", "manager"}
    )

    base_queryset = Task.objects.filter(
        tenant_id=request.user.tenant_id,
        is_deleted=False,
    )
    if not can_view_all:
        base_queryset = base_queryset.filter(Q(assigned_to=user) | Q(created_by=user))

    task_groups = {
        "today": base_queryset.filter(followup_date=today, status="PENDING"),
        "upcoming": base_queryset.filter(
            followup_date__gt=today,
            followup_date__lte=next_week,
            status="PENDING",
        ),
        "overdue": base_queryset.filter(
            followup_date__lt=today,
            status__in=["PENDING", "IN_PROGRESS"],
        ),
        "recurring": base_queryset.filter(is_recurring=True),
    }

    response_data = {}
    for group_name, queryset in task_groups.items():
        tasks = queryset.select_related(
            "assigned_to", "created_by", "company", "parent_task"
        ).prefetch_related("attachments", "recurring_instances")
        response_data[group_name] = {
            "count": queryset.count(),
            "tasks": TaskSerializer(
                tasks, many=True, context={"request": request}
            ).data,
        }

    return Response(response_data)



# lead csv import and sample data views
class LeadCSVImportView(APIView):
    def post(self, request):
        csv_file = request.FILES.get("file")

        if not csv_file:
            return Response(
                {"error": "A CSV or Excel file is required."}, status=status.HTTP_400_BAD_REQUEST
            )

        extension = csv_file.name.lower().rsplit(".", 1)[-1]
        if extension not in {"csv", "xls", "xlsx"}:
            return Response(
                {"error": "Only CSV, XLS, or XLSX files are allowed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if extension == "csv":
                decoded_file = csv_file.read().decode("utf-8-sig")
                sample = decoded_file[:8192]
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(
                    decoded_file.splitlines(),
                    dialect=dialect,
                )
                rows = (
                    {
                        (key or "").strip().lower(): (value or "")
                        for key, value in row.items()
                    }
                    for row in reader
                )
            elif extension == "xlsx":

                workbook = load_workbook(csv_file, read_only=True, data_only=True)
                sheet = workbook.active
                values = sheet.iter_rows(values_only=True)
                headers = [str(value or "").strip().lower() for value in next(values, ())]
                rows = (
                    {
                        header: _spreadsheet_cell_value(value)
                        for header, value in zip(headers, row)
                        if header
                    }
                    for row in values
                    if any(value is not None for value in row)
                )
            else:
                workbook = xlrd.open_workbook(file_contents=csv_file.read())
                sheet = workbook.sheet_by_index(0)
                headers = [str(value or "").strip().lower() for value in sheet.row_values(0)]

                def xls_rows():
                    for row_index in range(1, sheet.nrows):
                        row = {}
                        for column_index, header in enumerate(headers):
                            if not header:
                                continue
                            cell = sheet.cell(row_index, column_index)
                            if cell.ctype == xlrd.XL_CELL_DATE:
                                value = xlrd.xldate_as_datetime(
                                    cell.value, workbook.datemode
                                ).date().isoformat()
                            else:
                                value = _spreadsheet_cell_value(cell.value)
                            row[header] = value
                        yield row

                rows = xls_rows()

            total_rows = 0
            imported = 0
            duplicates = 0
            invalid = 0
            row_errors = []
            valid_sources = {value for value, _label in Lead.SOURCE_CHOICES}
            valid_statuses = {value for value, _label in Lead.STATUS_CHOICES}
            custom_field_keys = list(
                CustomLeadField.objects.filter(
                    tenant_id=request.user.tenant_id,
                    include_in_lead_form=True,
                ).values_list("key", flat=True)
            )

            for row in rows:
                total_rows += 1
                source = (row.get("source") or "").strip().upper()
                source = source if source in valid_sources else "OTHER"
                lead_status = (row.get("status") or "").strip().upper()
                lead_status = lead_status if lead_status in valid_statuses else "OTHER"
                data = {
                    "company_name": (row.get("company_name") or "").strip(),
                    "company_address": (row.get("company_address") or "").strip(),
                    "company_city": (row.get("company_city") or "").strip(),
                    "company_state": (row.get("company_state") or "").strip(),
                    "company_pincode": (row.get("company_pincode") or "").strip(),
                    "company_country": (row.get("company_country") or "India").strip(),
                    "company_gst_number": (row.get("company_gst_number") or "").strip(),
                    "company_details": (row.get("company_details") or "").strip(),
                    "personal_detail": (row.get("personal_detail") or "").strip(),
                    "custom_fields": {
                        key: (row.get(key) or "").strip()
                        for key in custom_field_keys
                    },
                    "contact_name": (row.get("contact_name") or "").strip(),
                    "contact_designation": (
                        row.get("contact_designation") or ""
                    ).strip(),
                    "contact_mobile": (row.get("contact_mobile") or "").strip(),
                    "contact_email": (row.get("contact_email") or "").strip(),
                    "enquiry_for": (row.get("enquiry_for") or "LEAD").strip().upper(),
                    "enquiry_date": _parse_import_date(row.get("enquiry_date"))
                    or timezone.localdate().isoformat(),
                    "source": source,
                    "status": lead_status,
                    "followup_date": _parse_import_date(row.get("followup_date")),
                    "followup_remarks": (row.get("followup_remarks") or "").strip(),
                    "category": None,
                    "is_opportunity": (row.get("is_opportunity") or "").strip().lower()
                    in {"1", "true", "yes", "y"},
                }
                category_name = (
                    row.get("category") or row.get("category_name") or ""
                ).strip()
                contact_email = data["contact_email"]
                if not contact_email:
                    invalid += 1
                    row_errors.append(
                        {
                            "row": total_rows + 1,
                            "errors": {
                                "contact_email": ["This field is required."]
                            },
                        }
                    )
                    continue
                if category_name:
                    category, _ = LeadCategory.objects.get_or_create(
                        tenant_id=request.user.tenant_id,
                        name__iexact=category_name,
                        defaults={"name": category_name},
                    )
                    data["category"] = category.pk
                if Lead.objects.filter(
                    tenant_id=request.user.tenant_id,
                    is_active=True,
                ).filter(
                    Q(contact__email__iexact=contact_email)
                    | Q(email__iexact=contact_email)
                ).exists():
                    duplicates += 1
                    continue
                serializer = LeadSerializer(
                    data=data,
                    context={"request": request},
                )
                if not serializer.is_valid():
                    invalid += 1
                    row_errors.append(
                        {"row": total_rows + 1, "errors": serializer.errors}
                    )
                    continue
                serializer.save(tenant_id=request.user.tenant_id)
                imported += 1

            return Response(
                {
                    "message": "Leads imported successfully.",
                    "total_rows": total_rows,
                    "imported": imported,
                    "duplicates": duplicates,
                    "invalid": invalid,
                    "row_errors": row_errors,
                },
                status=status.HTTP_201_CREATED,
            )

        except UnicodeDecodeError:
            return Response(
                {"error": "CSV must be UTF-8 encoded."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (ValueError, IndexError, KeyError) as exc:
            return Response(
                {"error": f"The uploaded spreadsheet could not be read: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class LeadSampleDataView(APIView):
    permission_classes = [IsAuthenticated]

    sample_leads = (
        {
            "company_name": "Sample Company One",
            "company_address": "123 Example Road",
            "company_city": "Mumbai",
            "company_state": "Maharashtra",
            "company_pincode": "400001",
            "company_country": "India",
            "personal_detail": "Interested in product updates",
            "contact_name": "Aarav Mehta",
            "contact_designation": "Purchase Manager",
            "contact_email": "aarav.mehta@example.com",
            "enquiry_date": "2026-01-15",
            "source": "WEBSITE",
            "status": "NEW",
        },
        {
            "company_name": "Sample Company Two",
            "company_address": "45 Demo Street",
            "company_city": "Pune",
            "company_state": "Maharashtra",
            "company_pincode": "411001",
            "company_country": "India",
            "personal_detail": "Prefers email communication",
            "contact_name": "Diya Sharma",
            "contact_designation": "Operations Manager",
            "contact_email": "diya.sharma@example.com",
            "enquiry_date": "2026-02-10",
            "source": "OTHER",
            "status": "NEW",
        },
        {
            "company_name": "Sample Company Three",
            "company_address": "8 Test Industrial Estate",
            "company_city": "Ahmedabad",
            "company_state": "Gujarat",
            "company_pincode": "380001",
            "company_country": "India",
            "personal_detail": "Follow up after the trade show",
            "contact_name": "Kabir Patel",
            "contact_designation": "Business Owner",
            "contact_email": "kabir.patel@example.com",
            "enquiry_date": "2026-03-05",
            "source": "REFERENCE",
            "status": "NEW",
        },
    )

    @transaction.atomic
    def post(self, request):
        created = 0
        existing = 0
        for lead_data in self.sample_leads:
            contact_email = lead_data["contact_email"]
            if Lead.objects.filter(
                tenant_id=request.user.tenant_id,
                is_active=True,
            ).filter(
                Q(contact__email__iexact=contact_email)
                | Q(email__iexact=contact_email)
            ).exists():
                existing += 1
                continue

            serializer = LeadSerializer(
                data=lead_data,
                context={"request": request},
            )
            serializer.is_valid(raise_exception=True)
            serializer.save(tenant_id=request.user.tenant_id)
            created += 1

        email_campaign_logger.info(
            "event=lead.sample_data_created actor_id=%s created=%s existing=%s",
            _campaign_actor_id(request),
            created,
            existing,
        )
        return Response(
            {"created": created, "existing": existing},
            status=status.HTTP_200_OK,
        )


class LeadOptionsView(APIView):
    def get(self, request):
        def to_options(choices):
            return [{"value": value, "label": label} for value, label in choices]

        return Response(
            {
                "enquiry_for": to_options(Lead.ENQUIRY_FOR_CHOICES),
                "source": to_options(Lead.SOURCE_CHOICES),
                "status": to_options(Lead.STATUS_CHOICES),
            },
            status=status.HTTP_200_OK,
        )


class LeadCategoryListCreateView(APIView):
    def get(self, request):
        categories = LeadCategory.objects.filter(
            tenant_id=request.user.tenant_id
        ).order_by("name", "id")
        return Response(
            LeadCategorySerializer(categories, many=True).data,
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = LeadCategorySerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        category, created = LeadCategory.objects.get_or_create(
            tenant_id=request.user.tenant_id,
            name__iexact=serializer.validated_data["name"],
            defaults={"name": serializer.validated_data["name"]},
        )
        return Response(
            LeadCategorySerializer(category).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def patch(self, request, pk):
        category = get_object_or_404(
            LeadCategory,
            pk=pk,
            tenant_id=request.user.tenant_id,
        )
        serializer = LeadCategorySerializer(
            category,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class LeadListView(APIView):

    def get(self, request):
        leads = (
            Lead.objects.filter(
                tenant_id=request.user.tenant_id,
                is_active=True,
            )
            .select_related("company", "contact", "category")
            .order_by("-enquiry_date", "-created_at")
        )
        suppressed_emails = set(
            EmailSuppression.objects.filter(
                tenant_id=request.user.tenant_id
            ).values_list("email", flat=True)
        )
        serializer = LeadSerializer(
            leads,
            many=True,
            context={"suppressed_emails": suppressed_emails, "request": request},
        )

        return Response(
            {"count": leads.count(), "results": serializer.data},
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = LeadSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save(tenant_id=request.user.tenant_id)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class LeadBulkUpdateView(APIView):
    editable_fields = {
        "company_name",
        "company_address",
        "company_city",
        "company_state",
        "company_pincode",
        "company_country",
        "company_gst_number",
        "company_details",
        "personal_detail",
        "contact_name",
        "contact_designation",
        "contact_mobile",
        "contact_email",
        "category",
        "enquiry_for",
        "enquiry_date",
        "source",
        "status",
        "followup_date",
        "followup_remarks",
    }

    @transaction.atomic
    def post(self, request):
        ids = request.data.get("ids")
        updates = request.data.get("updates")
        if (
            not isinstance(ids, list)
            or not ids
            or any(type(lead_id) is not int or lead_id < 1 for lead_id in ids)
        ):
            return Response(
                {"ids": "Provide a non-empty list of positive lead IDs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(updates, dict) or not updates:
            return Response(
                {"updates": "Provide at least one lead field to update."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        invalid_fields = set(updates) - self.editable_fields
        if invalid_fields:
            return Response(
                {"updates": f"Unsupported fields: {', '.join(sorted(invalid_fields))}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        leads = list(
            Lead.objects.filter(
                tenant_id=request.user.tenant_id,
                is_active=True,
                sr_no__in=set(ids),
            ).select_related(
                "company__city",
                "company__state",
                "company__country",
                "contact",
                "category",
            )
        )
        if len(leads) != len(set(ids)):
            return Response(
                {"ids": "One or more selected leads were not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        for lead in leads:
            company = lead.company
            contact = lead.contact
            data = {
                "company_name": company.name if company else "",
                "company_address": company.address if company else "",
                "company_city": company.city.name if company and company.city else "",
                "company_state": company.state.name if company and company.state else "",
                "company_pincode": company.pincode if company else "",
                "company_country": (
                    company.country.name if company and company.country else "India"
                ),
                "company_gst_number": company.gst_number if company else "",
                "company_details": company.details if company else "",
                "personal_detail": lead.personal_detail,
                "contact_name": contact.name if contact else lead.name,
                "contact_designation": contact.designation if contact else "",
                "contact_mobile": contact.phone if contact else lead.phone,
                "contact_email": contact.email if contact else lead.email or "",
                "category": lead.category_id,
                "enquiry_for": lead.enquiry_for,
                "enquiry_date": lead.enquiry_date,
                "source": lead.source,
                "status": lead.status,
                "followup_date": lead.followup_date,
                "followup_remarks": lead.followup_remarks,
            }
            data.update(updates)
            serializer = LeadSerializer(
                lead,
                data=data,
                context={"request": request},
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()

        return Response({"updated": len(leads)}, status=status.HTTP_200_OK)


class LeadDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Lead.objects.filter(is_active=True).select_related(
        "company", "contact", "category"
    )
    serializer_class = LeadSerializer

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(
            instance,
            self.request,
            module="Leads",
            restore_fields=("is_active",),
        )
        instance.is_active = False
        instance.save(update_fields=["is_active", "updated_at"])


class OpportunityListCreateView(generics.ListCreateAPIView):
    queryset = Opportunity.objects.filter(is_active=True).prefetch_related("modules")
    serializer_class = OpportunityCreateSerializer

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    def perform_create(self, serializer):
        serializer.save(tenant_id=self.request.user.tenant_id)


class OpportunityDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Opportunity.objects.filter(is_active=True).prefetch_related("modules")
    serializer_class = OpportunityCreateSerializer

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(
            instance,
            self.request,
            module="Opportunities",
            restore_fields=("is_active",),
        )
        instance.is_active = False
        instance.save(update_fields=["is_active", "updated_at"])


class OpportunityModuleListCreateView(generics.ListCreateAPIView):
    serializer_class = OpportunityModuleSerializer

    def get_opportunity(self):
        return get_object_or_404(
            _tenant_queryset(Opportunity.objects.all(), self.request),
            pk=self.kwargs["opportunity_id"],
            is_active=True,
        )

    def get_queryset(self):
        return _tenant_queryset(OpportunityModule.objects.filter(
            opportunity_id=self.kwargs["opportunity_id"],
            opportunity__is_active=True,
        ).order_by("module_number"), self.request, "opportunity__tenant")

    def perform_create(self, serializer):
        opportunity = self.get_opportunity()
        module_number = serializer.validated_data.get("module_number")
        if module_number is None:
            last_number = (
                opportunity.modules.order_by("-module_number")
                .values_list("module_number", flat=True)
                .first()
            )
            module_number = (last_number or 0) + 1
        serializer.save(opportunity=opportunity, module_number=module_number)


class OpportunityModuleDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = OpportunityModuleSerializer

    def get_queryset(self):
        return _tenant_queryset(OpportunityModule.objects.filter(
            opportunity_id=self.kwargs["opportunity_id"],
            opportunity__is_active=True,
        ), self.request, "opportunity__tenant")

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(instance, self.request, module="Opportunities")
        instance.delete()


class QuotationListCreateView(generics.ListCreateAPIView):
    queryset = (
        Quotation.objects.select_related(
            "company",
            "opportunity",
            "opportunity__company",
            "opportunity__lead__company",
            "created_by",
        )
        .prefetch_related(
            "items__module",
            "company__contacts",
            "opportunity__company__contacts",
            "opportunity__lead__company__contacts",
        )
        .all()
    )
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = _tenant_queryset(super().get_queryset(), self.request)
        status_filter = self.request.query_params.get("status")
        opportunity_id = self.request.query_params.get("opportunity")
        search = self.request.query_params.get("search")

        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if opportunity_id:
            queryset = queryset.filter(opportunity_id=opportunity_id)
        cpo_created = self.request.query_params.get("cpo_created")
        if cpo_created is not None:
            queryset = queryset.filter(cpo_created=cpo_created.lower() == "true")
        if search:
            queryset = queryset.filter(
                Q(quotation_number__icontains=search)
                | Q(opportunity__enquiry_for__icontains=search)
            )
        return queryset.order_by("-created_at")


class QuotationDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = (
        Quotation.objects.select_related(
            "company",
            "opportunity",
            "opportunity__company",
            "opportunity__lead__company",
            "created_by",
        )
        .prefetch_related(
            "items__module",
            "company__contacts",
            "opportunity__company__contacts",
            "opportunity__lead__company__contacts",
        )
        .all()
    )
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    @transaction.atomic
    def perform_destroy(self, instance):
        archive_before_delete(instance, self.request, module="Quotations")
        instance.delete()

def _generate_final_offer_pdf_bytes(quotation):
    company = quotation.company or (
        quotation.opportunity.company if quotation.opportunity else None
    )
    if company is None and quotation.opportunity:
        try:
            company = quotation.opportunity.lead.company
        except (Lead.DoesNotExist, AttributeError):
            company = None
    company_name = company.name if company else "N/A"
    city_name = company.city.name if company and company.city else "N/A"
    file_name = f"FINAL-OFFER-{quotation.quotation_number}.pdf"

    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    pdf.setTitle(file_name)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(72, height - 48, "FINAL OFFER")

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, height - 78, "Company:")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(160, height - 78, company_name)

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, height - 98, "Quotation No.:")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(160, height - 98, quotation.quotation_number)

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, height - 118, "FO Date:")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(
        160,
        height - 118,
        (quotation.fo_date or timezone.now().date()).strftime("%d-%m-%Y"),
    )

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, height - 138, "City:")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(160, height - 138, city_name)

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, height - 158, "Total:")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(160, height - 158, f"₹ {Decimal(quotation.total_amount or 0):,.2f}")

    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(72, height - 205, "Item")
    pdf.drawString(220, height - 205, "Description")
    pdf.drawString(470, height - 205, "Amount")
    pdf.line(72, height - 212, 540, height - 212)

    y = height - 235
    for index, item in enumerate(quotation.items.all(), start=1):
        label = item.module_name or f"Item {index}"
        description = item.description or "—"
        wrapped = wrap(description, width=42)
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(72, y, label[:30])
        pdf.setFont("Helvetica", 9)
        for offset, line in enumerate(wrapped[:3]):
            pdf.drawString(220, y - offset * 12, line[:80])
        pdf.drawRightString(540, y, f"₹ {Decimal(item.amount or 0):,.2f}")
        y -= 38
        if y < 90:
            pdf.showPage()
            y = height - 60

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, 90, "Terms & Conditions:")
    pdf.setFont("Helvetica", 9)
    terms = quotation.terms_conditions or "Standard quotation terms apply."
    for offset, line in enumerate(wrap(terms, width=110)[:6]):
        pdf.drawString(72, 72 + (offset * -12), line)

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(72, 30, "Thank you")
    pdf.save()
    return buffer.getvalue(), file_name


class GenerateFinalOfferView(generics.GenericAPIView):
    queryset = Quotation.objects.all()
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    def post(self, request, pk):
        quotation = self.get_object()
        pdf_bytes, file_name = _generate_final_offer_pdf_bytes(quotation)
        quotation.final_offer_generated = True
        quotation.fo_date = quotation.fo_date or timezone.now().date()
        quotation.final_offer_pdf.save(file_name, ContentFile(pdf_bytes), save=False)
        quotation.save(
            update_fields=[
                "final_offer_generated",
                "fo_date",
                "final_offer_pdf",
                "updated_at",
            ]
        )

        if (
            request.headers.get("Accept", "").lower().find("application/pdf") >= 0
            or request.GET.get("download") == "1"
        ):
            response = HttpResponse(pdf_bytes, content_type="application/pdf")
            response["Content-Disposition"] = f'inline; filename="{file_name}"'
            return response

        serializer = self.get_serializer(quotation)
        return Response(serializer.data, status=status.HTTP_200_OK)


class UpdateFinalOfferView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, pk):
        quotation = get_object_or_404(
            _tenant_queryset(Quotation.objects.select_for_update().select_related(
                "company", "company__city", "company__state", "opportunity"
            ), request),
            pk=pk,
        )
        serializer = FinalOfferUpdateSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.fields["items"].child.fields["module"].queryset = (
            OpportunityModule.objects.filter(
                opportunity__tenant_id=request.user.tenant_id
            )
        )
        serializer.is_valid(raise_exception=True)
        items_data = serializer.validated_data["items"]

        for item_data in items_data:
            module = item_data.get("module")
            if (
                module
                and quotation.opportunity_id
                and module.opportunity_id != quotation.opportunity_id
            ):
                return Response(
                    {
                        "items": "An item module must belong to this quotation's opportunity."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        archive_and_delete_queryset(
            quotation.items.all(), request, "Quotations"
        )
        for item_data in items_data:
            item_data = dict(item_data)
            module = item_data.pop("module", None)
            module_name = item_data.pop("module_name", "")
            QuotationItem.objects.create(
                quotation=quotation,
                module=module,
                module_name=module_name or (module.module_name if module else ""),
                **item_data,
            )

        subtotal = sum(
            (item.amount for item in quotation.items.all()),
            Decimal("0.00"),
        )
        taxable_amount = max(
            subtotal - Decimal(quotation.discount or 0), Decimal("0.00")
        )
        tax_amount = (
            taxable_amount * Decimal(quotation.tax_percentage or 0) / Decimal("100")
        )
        cgst_amount = (
            tax_amount / 2 if quotation.tax_type == "INTRA_STATE" else Decimal("0.00")
        )
        sgst_amount = cgst_amount
        igst_amount = (
            tax_amount
            if quotation.tax_type and quotation.tax_type != "INTRA_STATE"
            else Decimal("0.00")
        )

        quotation.fo_date = serializer.validated_data["fo_date"]
        quotation.subtotal = subtotal
        quotation.taxable_amount = taxable_amount
        quotation.tax_amount = tax_amount
        quotation.cgst_amount = cgst_amount
        quotation.sgst_amount = sgst_amount
        quotation.igst_amount = igst_amount
        quotation.total_amount = (
            taxable_amount + tax_amount + Decimal(quotation.packing_charges or 0)
        )
        quotation.final_offer_generated = True
        pdf_bytes, file_name = _generate_final_offer_pdf_bytes(quotation)
        old_pdf_name = (
            quotation.final_offer_pdf.name if quotation.final_offer_pdf else None
        )
        quotation.final_offer_pdf.save(file_name, ContentFile(pdf_bytes), save=False)
        quotation.save(
            update_fields=[
                "fo_date",
                "subtotal",
                "taxable_amount",
                "tax_amount",
                "cgst_amount",
                "sgst_amount",
                "igst_amount",
                "total_amount",
                "final_offer_generated",
                "final_offer_pdf",
                "updated_at",
            ]
        )
        if old_pdf_name and old_pdf_name != quotation.final_offer_pdf.name:
            quotation.final_offer_pdf.storage.delete(old_pdf_name)

        return Response(
            QuotationSerializer(quotation, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )



# create so from quotation

def _sales_order_pdf(sales_order):
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    y = height - 48

    def write_line(text, font="Helvetica", size=10, gap=16):
        nonlocal y
        if y < 55:
            pdf.showPage()
            y = height - 48
        pdf.setFont(font, size)
        pdf.drawString(48, y, str(text)[:110])
        y -= gap

    write_line("SALES ORDER", "Helvetica-Bold", 18, 24)
    write_line(f"Sales Order: {sales_order.so_number}", "Helvetica-Bold")
    write_line(f"Date: {sales_order.so_date}")
    write_line(f"Quotation: {sales_order.quotation.quotation_number}")
    write_line(f"Company: {sales_order.company.name}")
    for value in (
        sales_order.company.address,
        ", ".join(filter(None, [
            sales_order.company.city.name if sales_order.company.city else "",
            sales_order.company.state.name if sales_order.company.state else "",
            sales_order.company.pincode,
        ])),
    ):
        if value:
            for line in wrap(value, 90):
                write_line(line)
    write_line("Items", "Helvetica-Bold", 12, 20)
    for index, item in enumerate(sales_order.quotation.items.all(), start=1):
        write_line(f"{index}. {item.module_name or item.description} — {item.amount}")
        if item.requirements:
            for line in wrap(item.requirements, 90):
                write_line(line)
    write_line(f"Total: {sales_order.total_amount}", "Helvetica-Bold", 12)
    if sales_order.delivery_terms:
        write_line("Delivery terms", "Helvetica-Bold", 11)
        for line in wrap(sales_order.delivery_terms, 90):
            write_line(line)
    if sales_order.payment_terms:
        write_line("Payment terms", "Helvetica-Bold", 11)
        for line in wrap(sales_order.payment_terms, 90):
            write_line(line)
    if sales_order.remarks:
        write_line("Remarks", "Helvetica-Bold", 11)
        for line in wrap(sales_order.remarks, 90):
            write_line(line)
    pdf.save()
    return buffer.getvalue()


def _refresh_sales_order_pdf(sales_order):
    previous_name = sales_order.so_pdf.name if sales_order.so_pdf else None
    sales_order.so_pdf.save(
        f"{sales_order.so_number}.pdf",
        ContentFile(_sales_order_pdf(sales_order)),
        save=False,
    )
    sales_order.save(update_fields=["so_pdf", "updated_at"])
    if previous_name and previous_name != sales_order.so_pdf.name:
        sales_order.so_pdf.storage.delete(previous_name)




@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def create_sales_order_from_quotation(request, quotation_id):
    quotation = get_object_or_404(
        _tenant_queryset(Quotation.objects.select_for_update().select_related(
            "company", "opportunity__company", "opportunity__lead__company"
        ), request),
        pk=quotation_id,
    )
    if not quotation.cpo_created:
        return Response(
            {"detail": "Mark the quotation for CPO processing before creating a sales order."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if quotation.sales_orders.exists():
        return Response(
            {"detail": "Sales order already exists for this quotation"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    company = quotation.company
    if company is None and quotation.opportunity:
        company = quotation.opportunity.company
        if company is None:
            try:
                company = quotation.opportunity.lead.company
            except (Lead.DoesNotExist, AttributeError):
                company = None
    if company is None:
        return Response(
            {"detail": "A company must be linked to the quotation before creating a sales order."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    current_year = timezone.localdate().year
    last_so = (
        SalesOrder.objects.filter(
            tenant_id=request.user.tenant_id,
            so_number__startswith=f"SO-{current_year}-",
        )
        .order_by("-so_number")
        .first()
    )
    last_number = 0
    if last_so:
        try:
            last_number = int(last_so.so_number.rsplit("-", 1)[-1])
        except ValueError:
            last_number = 0
    so_number = f"SO-{current_year}-{last_number + 1:03d}"

    sales_order = SalesOrder.objects.create(
        so_number=so_number,
        so_date=timezone.localdate(),
        quotation=quotation,
        company=company,
        subtotal=quotation.subtotal,
        discount_amount=quotation.discount,
        taxable_amount=quotation.taxable_amount,
        tax_percentage=quotation.tax_percentage,
        tax_amount=quotation.tax_amount,
        total_amount=quotation.total_amount,
        tax_type=quotation.tax_type,
        cgst_amount=quotation.cgst_amount,
        sgst_amount=quotation.sgst_amount,
        igst_amount=quotation.igst_amount,
        packing_charges=quotation.packing_charges,
        payment_terms=request.data.get("payment_terms", ""),
        delivery_terms=request.data.get("delivery_terms", ""),
        remarks=request.data.get("remarks", ""),
        status="DRAFT",
        created_by=request.user,
        tenant_id=request.user.tenant_id,
    )
    _refresh_sales_order_pdf(sales_order)
    quotation.status = "CONVERTED"
    quotation.save(update_fields=["status", "updated_at"])

    return Response(
        {"so_number": sales_order.so_number, "id": sales_order.id},
        status=status.HTTP_201_CREATED,
    )



class SalesOrderListView(generics.ListAPIView):
    serializer_class = SalesOrderSerializer
    permission_classes = [IsAuthenticated]
    queryset = (
        SalesOrder.objects.select_related(
            "company", "company__city", "company__state", "company__country",
            "quotation", "created_by",
        )
        .prefetch_related("quotation__items__module", "company__contacts")
        .all()
    )

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)


class SalesOrderDetailView(generics.RetrieveUpdateAPIView):
    serializer_class = SalesOrderSerializer
    permission_classes = [IsAuthenticated]
    queryset = (
        SalesOrder.objects.select_related(
            "company", "company__city", "company__state", "company__country",
            "quotation", "created_by",
        )
        .prefetch_related("quotation__items__module", "company__contacts")
    )

    def get_queryset(self):
        return _tenant_queryset(super().get_queryset(), self.request)

    def perform_update(self, serializer):
        sales_order = serializer.save()
        _refresh_sales_order_pdf(sales_order)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_order_dashboard(request):
    period = request.query_params.get("period", "yearly")
    try:
        year = int(request.query_params.get("year", timezone.localdate().year))
        if not 1 <= year <= 9998:
            raise ValueError
    except (TypeError, ValueError):
        return Response(
            {"detail": "year must be a valid year between 1 and 9998."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if period == "custom":
        start_date = parse_date(request.query_params.get("start_date", ""))
        end_date = parse_date(request.query_params.get("end_date", ""))
        if not start_date or not end_date:
            return Response(
                {"detail": "Custom periods require valid start_date and end_date values."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if start_date > end_date:
            return Response(
                {"detail": "start_date must be on or before end_date."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        period_label = f"{start_date} to {end_date}"
    elif period == "quarterly":
        try:
            quarter = int(request.query_params.get("quarter", 1))
            if quarter not in range(1, 5):
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"detail": "quarter must be an integer from 1 to 4."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        start_month = (quarter - 1) * 3 + 1
        end_month = start_month + 2
        start_date = date(year, start_month, 1)
        end_date = date(year, end_month, monthrange(year, end_month)[1])
        period_label = f"Q{quarter} {year}"
    elif period == "half_yearly":
        try:
            half = int(request.query_params.get("half", 1))
            if half not in (1, 2):
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"detail": "half must be either 1 or 2."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        start_month, end_month = (1, 6) if half == 1 else (7, 12)
        start_date = date(year, start_month, 1)
        end_date = date(year, end_month, monthrange(year, end_month)[1])
        period_label = f"H{half} {year}"
    elif period == "yearly":
        start_date = date(year, 1, 1)
        end_date = date(year, 12, 31)
        period_label = f"Annual {year}"
    else:
        return Response(
            {"detail": "period must be yearly, quarterly, half_yearly, or custom."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    quotation_queryset = Quotation.objects.filter(
        tenant_id=request.user.tenant_id,
        quotation_date__gte=start_date,
        quotation_date__lte=end_date,
    )
    final_offer_queryset = quotation_queryset.filter(final_offer_generated=True)
    cpo_queryset = quotation_queryset.filter(cpo_date__isnull=False)
    sales_order_queryset = SalesOrder.objects.filter(
        tenant_id=request.user.tenant_id,
        so_date__gte=start_date,
        so_date__lte=end_date,
    )

    def total_amount(queryset):
        return float(queryset.aggregate(total=Sum("total_amount"))["total"] or 0)

    def conversion_rate(converted, total):
        return round(converted * 100 / total, 2) if total else 0

    def monthly_aggregates(queryset, date_field):
        aggregates = {}
        for row in (
            queryset.annotate(month=TruncMonth(date_field))
            .values("month")
            .annotate(count=Count("id"), amount=Sum("total_amount"))
            .order_by("month")
        ):
            month = row["month"]
            month_key = month.date() if isinstance(month, datetime) else month
            aggregates[month_key] = {
                "count": row["count"],
                "amount": float(row["amount"] or 0),
            }
        return aggregates

    quotations_by_month = monthly_aggregates(quotation_queryset, "quotation_date")
    final_offers_by_month = monthly_aggregates(final_offer_queryset, "quotation_date")
    cpos_by_month = monthly_aggregates(cpo_queryset, "quotation_date")
    sales_orders_by_month = monthly_aggregates(sales_order_queryset, "so_date")

    monthly_history = []
    month_start = date(start_date.year, start_date.month, 1)
    while month_start <= end_date:
        month_end = date(
            month_start.year,
            month_start.month,
            monthrange(month_start.year, month_start.month)[1],
        )
        bucket_date = month_start
        quotation_month = quotations_by_month.get(bucket_date, {})
        final_offer_month = final_offers_by_month.get(bucket_date, {})
        cpo_month = cpos_by_month.get(bucket_date, {})
        sales_order_month = sales_orders_by_month.get(bucket_date, {})
        monthly_history.append(
            {
                "month": month_start.strftime("%b %Y"),
                "quotations": quotation_month.get("count", 0),
                "quotations_amount": quotation_month.get("amount", 0),
                "fo": final_offer_month.get("count", 0),
                "fo_amount": final_offer_month.get("amount", 0),
                "cpo": cpo_month.get("count", 0),
                "cpo_amount": cpo_month.get("amount", 0),
                "so": sales_order_month.get("count", 0),
                "so_amount": sales_order_month.get("amount", 0),
            }
        )
        if month_end >= end_date:
            break
        next_month = month_start.month + 1
        month_start = date(
            month_start.year + (1 if next_month > 12 else 0),
            1 if next_month > 12 else next_month,
            1,
        )

    quotation_count = quotation_queryset.count()
    final_offer_count = final_offer_queryset.count()
    cpo_count = cpo_queryset.count()
    sales_order_count = sales_order_queryset.count()
    sales_orders_from_cpo = sales_order_queryset.filter(
        quotation__cpo_date__isnull=False
    ).count()

    return Response(
        {
            "period": period_label,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "summary": {
                "total_quotations": quotation_count,
                "quotations_amount": total_amount(quotation_queryset),
                "fo_generated": final_offer_count,
                "fo_amount": total_amount(final_offer_queryset),
                "cpo_received": cpo_count,
                "cpo_amount": total_amount(cpo_queryset),
                "total_so": sales_order_count,
                "so_amount": total_amount(sales_order_queryset),
                "conversion_rates": {
                    "quotation_to_fo": conversion_rate(final_offer_count, quotation_count),
                    "quotation_to_cpo": conversion_rate(cpo_count, quotation_count),
                    "cpo_to_sales_order": conversion_rate(sales_orders_from_cpo, cpo_count),
                },
            },
            "monthly_history": monthly_history,
        }
    )


class EmailLogListView(APIView):
    def get(self, request):
        logs = MessageLog.objects.filter(
            batch_lead__batch__tenant_id=request.user.tenant_id,
            channel=Channel.EMAIL,
        ).select_related(
            "batch_lead", "template"
        ).order_by("-sent_at")
        limit = request.query_params.get("limit")
        if limit is not None:
            try:
                limit = min(max(int(limit), 1), 100)
            except ValueError:
                return Response(
                    {"detail": "limit must be a positive integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            logs = logs[:limit]
        serializer = MessageLogSerializer(logs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class EmailCampaignSettingsView(APIView):
    def _tenant_id(self, request):
        if request.user.is_superuser:
            try:
                tenant_id = int(request.query_params.get("tenant_id", ""))
            except (TypeError, ValueError):
                return None
            if not Tenant.objects.filter(pk=tenant_id).exists():
                return None
            return tenant_id
        return request.user.tenant_id

    def get(self, request):
        tenant_id = self._tenant_id(request)
        if tenant_id is None:
            return Response(
                {"detail": "A valid tenant_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        campaign_settings, _ = EmailCampaignSettings.objects.get_or_create(
            tenant_id=tenant_id
        )
        return Response(
            EmailCampaignSettingsSerializer(
                campaign_settings, context={"request": request}
            ).data,
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        tenant_id = self._tenant_id(request)
        if tenant_id is None:
            return Response(
                {"detail": "A valid tenant_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        campaign_settings, _ = EmailCampaignSettings.objects.get_or_create(
            tenant_id=tenant_id
        )
        serializer = EmailCampaignSettingsSerializer(
            campaign_settings,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class IsSuperuserOnly(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_superuser)


class BackupListView(APIView):
    permission_classes = [IsSuperuserOnly]

    def get(self, request):
        purge_expired_backups()
        queryset = BackupRecord.objects.filter(
            restored_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).select_related("tenant", "deleted_by")
        module = request.query_params.get("module")
        if module:
            queryset = queryset.filter(module=module)
        search = request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(record_name__icontains=search)

        modules = list(
            BackupRecord.objects.filter(
                restored_at__isnull=True,
                expires_at__gt=timezone.now(),
            )
            .order_by("module")
            .values_list("module", flat=True)
            .distinct()
        )
        return Response(
            {
                "modules": modules,
                "results": [
                    {
                        "id": record.pk,
                        "module": record.module,
                        "record_name": record.record_name,
                        "model": record.model_label,
                        "object_id": record.object_id,
                        "tenant": record.tenant_name
                        or (record.tenant.name if record.tenant else None),
                        "deleted_by": (
                            record.deleted_by.get_username()
                            if record.deleted_by
                            else None
                        ),
                        "deleted_at": record.deleted_at,
                        "expires_at": record.expires_at,
                    }
                    for record in queryset
                ],
            }
        )


class BackupRestoreView(APIView):
    permission_classes = [IsSuperuserOnly]

    def post(self, request, pk):
        record = get_object_or_404(
            BackupRecord.objects.filter(
                restored_at__isnull=True,
                expires_at__gt=timezone.now(),
            ),
            pk=pk,
        )
        try:
            restored_count = restore_backup_group(record.deletion_group)
        except (ValueError, IntegrityError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({"restored": restored_count}, status=status.HTTP_200_OK)


class UnsubscribePageSettingsView(APIView):
    permission_classes = [IsSuperuserOnly]

    @staticmethod
    def _settings():
        settings_object, _ = UnsubscribePageSettings.objects.get_or_create(pk=1)
        return settings_object

    def get(self, request):
        serializer = UnsubscribePageSettingsSerializer(
            self._settings(), context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request):
        serializer = UnsubscribePageSettingsSerializer(
            self._settings(),
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class InboundReplyListView(APIView):
    def get(self, request):
        replies = InboundReply.objects.filter(
            tenant_id=request.user.tenant_id
        ).select_related(
            "batch_lead__lead", "batch_lead__batch"
        ).all()

        for parameter, lookup in (
            ("lead", "batch_lead__lead_id"),
            ("batch", "batch_lead__batch_id"),
        ):
            value = request.query_params.get(parameter)
            if value is None:
                continue
            try:
                identifier = int(value)
                if identifier < 1:
                    raise ValueError
            except ValueError:
                return Response(
                    {"detail": f"{parameter} must be a positive integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            replies = replies.filter(**{lookup: identifier})

        serializer = InboundReplySerializer(replies, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class InboundReplyDetailView(APIView):
    def get(self, request, pk):
        reply = self._get_reply(request, pk)
        return Response(InboundReplySerializer(reply).data, status=status.HTTP_200_OK)

    def post(self, request, pk):
        import base64
        from email.message import EmailMessage
        from email.utils import formataddr

        from accounts.gmail_oauth import GmailOAuthError, get_gmail_service
        from googleapiclient.errors import HttpError

        reply = self._get_reply(request, pk)
        if reply.batch_lead_id is None:
            return Response(
                {"detail": "This message is not matched to a campaign lead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = str(request.data.get("body", "")).strip()
        subject = str(request.data.get("subject", "")).strip()
        if not body:
            return Response({"detail": "Reply message is required."}, status=status.HTTP_400_BAD_REQUEST)

        mailbox = GmailMailbox.objects.filter(tenant_id=request.user.tenant_id).exclude(encrypted_credentials="").first()
        if mailbox is None:
            return Response({"detail": "Connect and authorize a Gmail mailbox before sending replies."}, status=status.HTTP_400_BAD_REQUEST)

        recipient = reply.sender_email.strip()
        if not recipient:
            return Response({"detail": "The reply sender address is missing."}, status=status.HTTP_400_BAD_REQUEST)

        if not subject:
            subject = reply.subject or "Re: Campaign email"
        if not subject.casefold().startswith("re:"):
            subject = f"Re: {subject}"

        message = EmailMessage()
        message["From"] = formataddr((mailbox.email, mailbox.email))
        message["To"] = recipient
        message["Subject"] = subject
        if reply.message_id:
            message["In-Reply-To"] = reply.message_id
            message["References"] = reply.message_id
        message.set_content(body)

        try:
            service = get_gmail_service(mailbox)
            raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
            sent = service.users().messages().send(
                userId="me",
                body={"raw": raw_message},
            ).execute()
        except (GmailOAuthError, HttpError) as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as error:
            logger.exception("Failed to send Gmail reply to %s", recipient)
            return Response({"detail": "The reply could not be sent."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        reply.batch_lead.replied = True
        reply.batch_lead.replied_at = timezone.now()
        reply.batch_lead.save(update_fields=["replied", "replied_at"])
        return Response({"detail": "Reply sent successfully.", "message_id": sent.get("id", "")}, status=status.HTTP_200_OK)

    @staticmethod
    def _get_reply(request, pk):
        return get_object_or_404(
            InboundReply.objects.filter(
                tenant_id=request.user.tenant_id
            ).select_related("batch_lead__lead", "batch_lead__batch"),
            pk=pk,
        )


class EmailSignatureViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = EmailSignature.objects.all()
    serializer_class = EmailSignatureSerializer

    def perform_create(self, serializer):
        tenant_id = self.request.user.tenant_id
        if not EmailSignature.objects.filter(tenant_id=tenant_id).exists():
            serializer.validated_data["is_default"] = True
        if serializer.validated_data.get("is_default"):
            EmailSignature.objects.filter(tenant_id=tenant_id, is_default=True).update(is_default=False)
        serializer.save(tenant_id=tenant_id)

    def perform_update(self, serializer):
        tenant_id = self.request.user.tenant_id
        if serializer.validated_data.get("is_default"):
            EmailSignature.objects.filter(tenant_id=tenant_id, is_default=True).exclude(pk=serializer.instance.pk).update(is_default=False)
        elif not EmailSignature.objects.filter(tenant_id=tenant_id, is_default=True).exclude(pk=serializer.instance.pk).exists():
            serializer.validated_data["is_default"] = True
        serializer.save()

    def perform_destroy(self, instance):
        tenant_id = instance.tenant_id
        was_default = instance.is_default
        super().perform_destroy(instance)
        if was_default:
            replacement = EmailSignature.objects.filter(tenant_id=tenant_id).order_by("id").first()
            if replacement:
                replacement.is_default = True
                replacement.save(update_fields=["is_default"])


class EmailTemplateViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = MessageTemplate.objects.all()
    serializer_class = MessageTemplateSerializer

    def perform_create(self, serializer):
        template = serializer.save(tenant_id=self.request.user.tenant_id)
        email_campaign_logger.info(
            "event=template.created actor_id=%s template_id=%s",
            _campaign_actor_id(self.request),
            template.pk,
        )

    def perform_update(self, serializer):
        template = serializer.save()
        email_campaign_logger.info(
            "event=template.updated actor_id=%s template_id=%s fields=%s",
            _campaign_actor_id(self.request),
            template.pk,
            ",".join(sorted(serializer.validated_data)),
        )

    def perform_destroy(self, instance):
        template_id = instance.pk
        super().perform_destroy(instance)
        email_campaign_logger.info(
            "event=template.deleted actor_id=%s template_id=%s",
            _campaign_actor_id(self.request),
            template_id,
        )


class CustomLeadFieldViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = CustomLeadField.objects.all()
    serializer_class = CustomLeadFieldSerializer


class EmailSequenceViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = Sequence.objects.all()
    serializer_class = SequenceSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "list":
            queryset = queryset.filter(is_auto_generated=False)
        return queryset

    def perform_create(self, serializer):
        sequence = serializer.save(tenant_id=self.request.user.tenant_id)
        email_campaign_logger.info(
            "event=sequence.created actor_id=%s sequence_id=%s",
            _campaign_actor_id(self.request),
            sequence.pk,
        )

    def perform_update(self, serializer):
        sequence = serializer.save()
        email_campaign_logger.info(
            "event=sequence.updated actor_id=%s sequence_id=%s fields=%s",
            _campaign_actor_id(self.request),
            sequence.pk,
            ",".join(sorted(serializer.validated_data)),
        )

    def perform_destroy(self, instance):
        sequence_id = instance.pk
        super().perform_destroy(instance)
        email_campaign_logger.info(
            "event=sequence.deleted actor_id=%s sequence_id=%s",
            _campaign_actor_id(self.request),
            sequence_id,
        )


class EmailSequenceStepViewSet(viewsets.ModelViewSet):
    queryset = SequenceStep.objects.all()
    serializer_class = SequenceStepSerializer

    def get_queryset(self):
        queryset = _tenant_queryset(
            super().get_queryset(),
            self.request,
            "sequence__tenant",
        )
        if self.action == "list":
            queryset = queryset.exclude(sequence__is_auto_generated=True)
        return queryset

    def perform_create(self, serializer):
        step = serializer.save()
        email_campaign_logger.info(
            "event=sequence_step.created actor_id=%s sequence_id=%s step_id=%s step_number=%s",
            _campaign_actor_id(self.request),
            step.sequence_id,
            step.pk,
            step.step_number,
        )

    def perform_update(self, serializer):
        step = serializer.save()
        email_campaign_logger.info(
            "event=sequence_step.updated actor_id=%s sequence_id=%s step_id=%s",
            _campaign_actor_id(self.request),
            step.sequence_id,
            step.pk,
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        sequence_id = instance.sequence_id
        step_id = instance.pk
        archive_before_delete(instance, self.request, module="Email sequences")
        instance.delete()
        email_campaign_logger.info(
            "event=sequence_step.deleted actor_id=%s sequence_id=%s step_id=%s",
            _campaign_actor_id(self.request),
            sequence_id,
            step_id,
        )


class BatchViewSet(TenantScopedViewSetMixin, viewsets.ModelViewSet):
    queryset = Batch.objects.select_related("sequence", "category")
    serializer_class = BatchSerializer

    def get_queryset(self):
        return super().get_queryset().exclude(status=Batch.Status.INACTIVE).annotate(
            lead_count=Count("batch_leads")
        )

    def perform_create(self, serializer):
        batch = serializer.save(tenant_id=self.request.user.tenant_id)
        email_campaign_logger.info(
            "event=campaign.created actor_id=%s campaign_id=%s recipient_count=%s",
            _campaign_actor_id(self.request),
            batch.pk,
            batch.batch_leads.count(),
        )
        self._automatic_email_result = None
        if batch.status != Batch.Status.SENDING:
            return
        transaction.on_commit(
            lambda batch_id=batch.pk: setattr(
                self,
                "_automatic_email_result",
                self._process_immediate_email_campaign(batch_id),
            )
        )

    def perform_update(self, serializer):
        previous_status = serializer.instance.status
        batch = serializer.save()
        email_campaign_logger.info(
            "event=campaign.updated actor_id=%s campaign_id=%s fields=%s",
            _campaign_actor_id(self.request),
            batch.pk,
            ",".join(sorted(serializer.validated_data)),
        )
        if batch.status == Batch.Status.SENDING and previous_status != Batch.Status.SENDING:
            transaction.on_commit(
                lambda batch_id=batch.pk: self._process_immediate_email_campaign(batch_id)
            )

    @transaction.atomic
    def perform_destroy(self, instance):
        campaign_id = instance.pk
        archive_before_delete(
            instance,
            self.request,
            module="Email campaigns",
            restore_fields=("status",),
            restore_values={"status": Batch.Status.PAUSED},
        )
        instance.transition_to(
            Batch.Status.INACTIVE,
            reason="Campaign deleted",
            actor=self.request.user,
        )
        email_campaign_logger.info(
            "event=campaign.inactivated actor_id=%s campaign_id=%s",
            _campaign_actor_id(self.request),
            campaign_id,
        )

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        automatic_email_result = getattr(self, "_automatic_email_result", None)
        if automatic_email_result is not None:
            response.data["automatic_email"] = automatic_email_result
        return response

    @staticmethod
    def _process_immediate_email_campaign(batch_id):
        try:
            batch = (
                Batch.objects.select_related("sequence")
                .prefetch_related("sequence__steps")
                .get(pk=batch_id, status=Batch.Status.SENDING)
            )
        except Batch.DoesNotExist:
            logger.warning(
                "Skipping immediate campaign processing: batch %s no longer exists.",
                batch_id,
            )
            return None

        if batch.status != Batch.Status.SENDING:
            logger.info(
                "Skipping immediate processing for batch %s: status is %s.",
                batch.pk,
                batch.status,
            )
            return None
        if not batch.sequence_id:
            logger.info(
                "Skipping immediate processing for batch %s: no sequence is assigned.",
                batch.pk,
            )
            return None
        if batch.sequence.channel != Channel.EMAIL:
            logger.info(
                "Skipping immediate processing for batch %s: channel is %s.",
                batch.pk,
                batch.sequence.channel,
            )
            return None

        first_step = batch.sequence.steps.order_by("step_number").first()
        if first_step is None:
            logger.warning(
                "Skipping immediate processing for batch %s: sequence %s has no steps.",
                batch.pk,
                batch.sequence_id,
            )
            return None
        if first_step.delay_days != 0 or first_step.delay_minutes != 0:
            logger.info(
                "Skipping immediate processing for batch %s: first step delay is "
                "%s days and %s minutes.",
                batch.pk,
                first_step.delay_days,
                first_step.delay_minutes,
            )
            return None

        output = StringIO()
        try:
            call_command(
                "process_email_campaign",
                batch_id=batch.pk,
                stdout=output,
            )
        except Exception as error:
            batch = Batch.objects.filter(pk=batch_id).first()
            if batch and batch.status == Batch.Status.SENDING:
                batch.batch_leads.filter(
                    completed=False,
                    failed=False,
                    replied=False,
                    unsubscribed=False,
                ).update(failed=True, last_error=str(error))
                batch.transition_to(
                    Batch.Status.FAILED,
                    reason="Campaign execution failed",
                    error=str(error),
                    failed_at=timezone.now(),
                    completed_at=timezone.now(),
                    last_error=str(error),
                )
            email_campaign_logger.exception(
                "event=automatic_email_processing.failed campaign_id=%s",
                batch_id,
            )
            logger.exception(
                "Immediate email campaign processing failed for batch %s.",
                batch_id,
            )
            raise

        command_output = output.getvalue()
        sent_count = command_output.count("Sent to ")
        failed_count = command_output.count("Failed ")
        logger.info(
            "Immediate email campaign processing finished for batch %s: %s",
            batch.pk,
            command_output.strip() or "no command output",
        )
        return {"sent": sent_count, "failed": failed_count}

    @action(detail=True, methods=["get"], url_path="leads")
    def get_batch_leads(self, request, pk=None):
        batch = self.get_object()
        leads = batch.batch_leads.select_related("lead").order_by("pk")
        unsubscribed = request.query_params.get("unsubscribed")
        if unsubscribed in {"true", "false"}:
            leads = leads.filter(unsubscribed=(unsubscribed == "true"))
        try:
            page = max(1, int(request.query_params.get("page", 1)))
            page_size = min(100, max(1, int(request.query_params.get("page_size", 25))))
        except (TypeError, ValueError):
            return Response({"detail": "page and page_size must be integers."}, status=400)
        total = leads.count()
        start = (page - 1) * page_size
        serializer = BatchLeadSerializer(leads[start : start + page_size], many=True)
        return Response({
            "count": total,
            "next": page + 1 if start + page_size < total else None,
            "previous": page - 1 if page > 1 else None,
            "results": serializer.data,
        })

    def _send_now(self, batch, template_id=None, enquiry_date=None, batch_lead=None):
        if batch.status not in {
            Batch.Status.DRAFT,
            Batch.Status.SCHEDULED,
            Batch.Status.SENDING,
        }:
            return Response(
                {"detail": "This campaign cannot be sent in its current status."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if batch.sequence_id and batch.sequence.channel != Channel.EMAIL:
            return Response(
                {"detail": "Send now is only available for email campaigns."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        template = None
        if template_id is not None:
            template = get_object_or_404(
                MessageTemplate.objects.filter(
                    tenant_id=self.request.user.tenant_id
                ),
                pk=template_id,
            )
            if template.channel != Channel.EMAIL:
                return Response(
                    {"detail": "Choose an email template."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if not batch.sequence_id and template is None:
            return Response(
                {"detail": "Choose an email template before sending."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not batch.sequence_id and template is not None:
            sequence = Sequence.objects.create(
                name=f"{batch.name} - One-time email",
                channel=Channel.EMAIL,
                is_auto_generated=True,
                tenant_id=batch.tenant_id,
            )
            SequenceStep.objects.create(
                sequence=sequence,
                step_number=1,
                template=template,
            )
            batch.sequence = sequence
            batch.save(update_fields=["sequence"])
        batch.transition_to(
            Batch.Status.SENDING,
            reason="Campaign sent now by user",
            actor=self.request.user,
            scheduled_at=None,
            started_at=batch.started_at or timezone.now(),
        )
        output = StringIO()
        command_options = {"batch_id": batch.pk, "force": True, "stdout": output}
        if template is not None:
            command_options["template_id"] = template.pk
        if enquiry_date:
            command_options["enquiry_date"] = enquiry_date.isoformat()
        if batch_lead is not None:
            command_options["batch_lead_id"] = batch_lead.pk
        try:
            call_command("process_email_campaign", **command_options)
        except Exception as error:
            batch.batch_leads.filter(
                completed=False,
                failed=False,
                replied=False,
                unsubscribed=False,
            ).update(failed=True, last_error=str(error))
            batch.transition_to(
                Batch.Status.FAILED,
                reason="Campaign execution failed",
                error=str(error),
                failed_at=timezone.now(),
                completed_at=timezone.now(),
                last_error=str(error),
                actor=self.request.user,
            )
            email_campaign_logger.exception(
                "event=email_send.failed actor_id=%s campaign_id=%s lead_id=%s",
                _campaign_actor_id(self.request),
                batch.pk,
                batch_lead.lead_id if batch_lead else "all",
            )
            raise

        result = output.getvalue()
        sent_count = result.count("Sent to ")
        failed_count = result.count("Failed ")
        email_campaign_logger.info(
            "event=email_send.completed actor_id=%s campaign_id=%s lead_id=%s sent=%s failed=%s",
            _campaign_actor_id(self.request),
            batch.pk,
            batch_lead.lead_id if batch_lead else "all",
            sent_count,
            failed_count,
        )
        if not sent_count:
            detail = result.strip() or "No eligible email was sent."
            return Response(
                {"detail": detail, "sent": 0, "failed": failed_count},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {"sent": sent_count, "failed": failed_count},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="send-now")
    def send_now(self, request, pk=None):
        batch = self.get_object()
        template_id = request.data.get("template")
        if not template_id and not batch.sequence_id:
            return Response(
                {"detail": "Choose an email template before sending."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if template_id:
            try:
                template_id = int(template_id)
            except (TypeError, ValueError):
                return Response(
                    {"template": "Choose a valid email template."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        enquiry_date_value = request.data.get("enquiry_date")
        enquiry_date = None
        if enquiry_date_value:
            if not isinstance(enquiry_date_value, str):
                return Response(
                    {"enquiry_date": "Enter a valid date."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            enquiry_date = parse_date(enquiry_date_value)
            if enquiry_date is None:
                return Response(
                    {"enquiry_date": "Enter a valid date."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return self._send_now(
            batch,
            template_id=template_id,
            enquiry_date=enquiry_date,
        )

    @action(
        detail=True,
        methods=["post"],
        url_path=r"leads/(?P<lead_id>\d+)/send-now",
        url_name="send-lead-now",
    )
    def send_lead_now(self, request, pk=None, lead_id=None):
        batch = self.get_object()
        batch_lead = get_object_or_404(batch.batch_leads, lead_id=lead_id)
        return self._send_now(batch, batch_lead=batch_lead)

    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel_batch(self, request, pk=None):
        batch = self.get_object()
        if batch.status not in {Batch.Status.DRAFT, Batch.Status.SCHEDULED}:
            return Response(
                {"detail": "Only a draft or scheduled campaign can be cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        batch.transition_to(
            Batch.Status.CANCELLED,
            reason="Campaign cancelled by user",
            actor=request.user,
            cancelled_at=timezone.now(),
        )
        return Response(BatchSerializer(batch, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="retry")
    def retry_batch(self, request, pk=None):
        batch = self.get_object()
        if batch.status != Batch.Status.FAILED:
            return Response(
                {"detail": "Only a failed campaign can be retried."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        failed_leads = batch.batch_leads.filter(failed=True)
        if not failed_leads.exists():
            return Response(
                {"detail": "There are no failed recipients to retry."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        failed_leads.update(failed=False, last_error="")
        batch.transition_to(
            Batch.Status.SENDING,
            reason="Failed recipients retried by user",
            actor=request.user,
        )
        output = StringIO()
        try:
            call_command("process_email_campaign", batch_id=batch.pk, stdout=output)
        except Exception as error:
            batch.transition_to(
                Batch.Status.FAILED,
                reason="Campaign retry failed",
                error=str(error),
                actor=request.user,
                failed_at=timezone.now(),
                last_error=str(error),
            )
            raise
        batch.refresh_from_db()
        return Response(
            {
                "status": batch.status,
                "sent": output.getvalue().count("Sent to "),
                "failed": output.getvalue().count("Failed "),
            }
        )

    @action(detail=True, methods=["patch"], url_path="pause", url_name="pause")
    def pause_batch(self, request, pk=None):
        batch = self.get_object()
        if batch.status not in {Batch.Status.SENDING, Batch.Status.SCHEDULED}:
            return Response(
                {"detail": "Only a sending or scheduled campaign can be paused."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        resume_to = batch.status
        batch.transition_to(
            Batch.Status.PAUSED,
            reason="Campaign paused by user",
            actor=request.user,
            paused_from_status=resume_to,
        )
        email_campaign_logger.info(
            "event=campaign.paused actor_id=%s campaign_id=%s",
            _campaign_actor_id(request),
            batch.pk,
        )
        return Response({"status": "Batch paused."}, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="resume")
    def resume(self, request, pk=None):
        batch = self.get_object()
        if batch.status != Batch.Status.PAUSED:
            return Response(
                {"detail": "Only a paused campaign can be resumed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        resume_to = batch.paused_from_status or Batch.Status.SENDING
        batch.transition_to(
            resume_to,
            reason="Campaign resumed by user",
            actor=request.user,
            paused_from_status="",
        )
        email_campaign_logger.info(
            "event=campaign.resumed actor_id=%s campaign_id=%s",
            _campaign_actor_id(request),
            batch.pk,
        )
        automatic_email_result = []
        if resume_to == Batch.Status.SENDING:
            transaction.on_commit(
                lambda batch_id=batch.pk: automatic_email_result.append(
                    self._process_immediate_email_campaign(batch_id)
                )
            )
        response_data = {"status": batch.status}
        if automatic_email_result and automatic_email_result[0] is not None:
            response_data["automatic_email"] = automatic_email_result[0]
        return Response(response_data, status=status.HTTP_200_OK)


# mailgun webhook endpoint for email campaign events
@csrf_exempt
def mailgun_webhook(request):
    if request.method != "POST":
        return JsonResponse(
            {"error": "POST method required"},
            status=405,
        )

    try:
        # Parse Mailgun event webhook JSON payload
        data = json.loads(request.body)

        # Safely extract signature information
        signature_data = (
            data.get("signature", {})
            if isinstance(data, dict)
            else {}
        )

        # Validate signature
        signature_valid = _is_valid_mailgun_signature(signature_data)

        # Diagnostic logging: never log the actual token, signature, or key
        email_campaign_logger.info(
            "event=mailgun_webhook.signature_check "
            "payload_is_dict=%s signature_is_dict=%s "
            "timestamp_present=%s token_present=%s "
            "signature_present=%s valid=%s",
            isinstance(data, dict),
            isinstance(signature_data, dict),
            bool(signature_data.get("timestamp"))
            if isinstance(signature_data, dict)
            else False,
            bool(signature_data.get("token"))
            if isinstance(signature_data, dict)
            else False,
            bool(signature_data.get("signature"))
            if isinstance(signature_data, dict)
            else False,
            signature_valid,
        )

        if not signature_valid:
            email_campaign_logger.warning(
                "event=mailgun_webhook.rejected reason=invalid_signature"
            )
            return JsonResponse(
                {"error": "Webhook signature is invalid."},
                status=403,
            )

        # Extract event information
        event_data = data.get("event-data", {})

        if not isinstance(event_data, dict):
            email_campaign_logger.warning(
                "event=mailgun_webhook.rejected reason=invalid_event_data"
            )
            return JsonResponse(
                {"error": "Invalid event-data payload."},
                status=400,
            )

        event = event_data.get("event", "")
        recipient = (
            event_data.get("recipient", "").strip().lower()
            if isinstance(event_data.get("recipient", ""), str)
            else ""
        )

        email_campaign_logger.info(
            "event=mailgun_webhook.received event_type=%s recipient_present=%s",
            event,
            bool(recipient),
        )

        # Mailgun event → MessageLog status
        event_status_map = {
            "accepted": MessageLog.Status.ACCEPTED,
            "delivered": MessageLog.Status.DELIVERED,
            "opened": MessageLog.Status.OPENED,
            "clicked": MessageLog.Status.CLICKED,
            "failed": MessageLog.Status.FAILED,
            "complained": MessageLog.Status.COMPLAINED,
            "unsubscribed": MessageLog.Status.UNSUBSCRIBED,
        }

        new_status = event_status_map.get(event)

        if not new_status:
            email_campaign_logger.info(
                "event=mailgun_webhook.ignored event_type=%s reason=unhandled_event",
                event,
            )
            return JsonResponse(
                {
                    "status": "ignored",
                    "event": event,
                    "message": "Event is not handled",
                }
            )

        # Process unsubscribe events
        if event == "unsubscribed":
            if not recipient:
                return JsonResponse(
                    {"error": "Unsubscribe event has no recipient."},
                    status=400,
                )

            recipient_batch_leads = BatchLead.objects.filter(
                email__iexact=recipient
            )

            tenant_ids = list(
                recipient_batch_leads.values_list(
                    "batch__tenant_id",
                    flat=True,
                ).distinct()
            )

            if len(tenant_ids) == 1:
                record_unsubscribe(
                    recipient,
                    tenant_id=tenant_ids[0],
                )

        # Match the Mailgun event to the existing email log
        message_id = (
            event_data.get("message", {})
            .get("headers", {})
            .get("message-id", "")
        )

        if isinstance(message_id, str):
            message_id = message_id.strip().strip("<>").lower()
        else:
            message_id = ""

        email_log = (
            MessageLog.objects.filter(
                channel=Channel.EMAIL,
                provider_message_id=message_id,
            ).first()
            if message_id
            else None
        )

        if not email_log:
            if event == "unsubscribed":
                email_campaign_logger.info(
                    "event=mailgun_status.received "
                    "event_type=%s status=suppressed",
                    event,
                )
                return JsonResponse(
                    {
                        "status": "suppressed",
                        "event": event,
                    }
                )

            email_campaign_logger.warning(
                "event=mailgun_status.unmatched "
                "event_type=%s message_id_present=%s",
                event,
                bool(message_id),
            )

            return JsonResponse(
                {
                    "status": "not_found",
                    "event": event,
                    "recipient": recipient,
                }
            )

        # Ensure unsubscribe is recorded against the matched tenant
        if event == "unsubscribed" and recipient:
            record_unsubscribe(
                recipient,
                tenant_id=email_log.batch_lead.batch.tenant_id,
            )

        # Do not overwrite a replied status
        if email_log.status == MessageLog.Status.REPLIED:
            email_campaign_logger.info(
                "event=mailgun_status.ignored "
                "message_log_id=%s event_type=%s reason=already_replied",
                email_log.pk,
                event,
            )

            return JsonResponse(
                {
                    "status": "unchanged",
                    "event": event,
                    "message_log_id": email_log.pk,
                    "message_status": MessageLog.Status.REPLIED,
                }
            )

        # Update the email log status
        update_fields = ["status"]
        
        if event == "failed":
            delivery_status = event_data.get("delivery-status", {})
            if not isinstance(delivery_status, dict):
                delivery_status = {}
        
            failure_reason = (
                delivery_status.get("message")
                or delivery_status.get("description")
                or delivery_status.get("reason")
                or event_data.get("reason")
                or ""
            )
        
            if failure_reason:
                email_log.error = str(failure_reason)
                update_fields.append("error")
        
        email_log.status = new_status
        email_log.save(update_fields=update_fields)

        email_campaign_logger.info(
            "event=mailgun_status.updated "
            "message_log_id=%s event_type=%s status=%s",
            email_log.pk,
            event,
            new_status,
        )

        return JsonResponse(
            {
                "status": "updated",
                "event": event,
                "recipient": recipient,
                "email_log_id": email_log.id,
                "message_log_id": email_log.id,
                "message_status": new_status,
            }
        )

    except json.JSONDecodeError:
        email_campaign_logger.warning(
            "event=mailgun_webhook.rejected reason=invalid_json"
        )
        return JsonResponse(
            {
                "status": "error",
                "error": "Invalid JSON payload",
            },
            status=400,
        )

    except Exception:
        logger.exception("Mailgun webhook failed.")
        email_campaign_logger.exception(
            "event=mailgun_webhook.failed"
        )

        return JsonResponse(
            {
                "status": "error",
                "error": "Mailgun webhook processing failed.",
            },
            status=500,
        )
        


# Unsubscribe endpoint for email campaigns
@csrf_exempt
def campaign_unsubscribe(request, token):
    if request.method not in ("GET", "POST"):
        return HttpResponse("Method not allowed.", status=405)

    batch_lead = resolve_unsubscribe_token(token)
    if batch_lead is None:
        return HttpResponse(
            "This unsubscribe link is invalid or no longer valid.", status=404
        )

    campaign_settings = UnsubscribePageSettings.objects.filter(pk=1).first()
    local, _, domain = (batch_lead.email or "").partition("@")
    masked_email = f"{local[:1]}***@{domain}" if domain else ""
    page_context = {
        "company_name": campaign_settings.unsubscribe_company_name if campaign_settings else "",
        "support_email": campaign_settings.unsubscribe_support_email if campaign_settings else "",
        "company_address": campaign_settings.unsubscribe_company_address if campaign_settings else "",
        "brand_color": campaign_settings.unsubscribe_brand_color if campaign_settings else "",
        "logo_url": (
            campaign_settings.unsubscribe_logo.url
            if campaign_settings and campaign_settings.unsubscribe_logo
            else campaign_settings.unsubscribe_logo_url if campaign_settings else ""
        ),
        "masked_email": masked_email,
    }

    if request.method == "GET":
        page_context.update(
            already_unsubscribed=(
                batch_lead.unsubscribed
                or is_email_suppressed(
                    batch_lead.email,
                    tenant_id=batch_lead.batch.tenant_id,
                )
            ),
            completed=False,
            mailgun_sync_failed=False,
        )
        return render(
            request,
            "campaigns/unsubscribe.html",
            page_context,
        )

    record_unsubscribe(
        batch_lead.email,
        tenant_id=batch_lead.batch.tenant_id,
    )
    email_campaign_logger.info(
        "event=recipient.unsubscribed campaign_id=%s batch_lead_id=%s",
        batch_lead.batch_id,
        batch_lead.pk,
    )
    mailgun_sync_failed = False
    try:
        sync_mailgun_suppression(batch_lead.email)
    except (ImproperlyConfigured, requests.RequestException):
        email_campaign_logger.exception(
            "event=mailgun_suppression_sync.failed batch_id=%s batch_lead_id=%s",
            batch_lead.batch_id,
            batch_lead.pk,
        )
        logger.exception("Could not sync an unsubscribe to Mailgun.")
        mailgun_sync_failed = True

    page_context.update(
        already_unsubscribed=False,
        completed=True,
        mailgun_sync_failed=mailgun_sync_failed,
    )
    return render(
        request,
        "campaigns/unsubscribe.html",
        page_context,
    )
    
    

# validate Mailgun webhook signature 

def _is_valid_mailgun_signature(signature_data):
    signing_keys = [
        getattr(settings, "ANYMAIL", {}).get("MAILGUN_WEBHOOK_SIGNING_KEY", "")
    ]
    encrypted_keys = TenantMailgunSettings.objects.exclude(
        encrypted_webhook_signing_key=""
    ).values_list("tenant_id", "encrypted_webhook_signing_key")

    for tenant_id, encrypted_key in encrypted_keys:
        try:
            signing_keys.append(decrypt_mailgun_secret(encrypted_key))
        except Exception:
            email_campaign_logger.warning(
                "event=mailgun_webhook.tenant_key_undecryptable tenant_id=%s",
                tenant_id,
            )

    timestamp = str(signature_data.get("timestamp", ""))
    token = str(signature_data.get("token", ""))
    signature = str(signature_data.get("signature", ""))

    if not timestamp or not token or not signature:
        return False

    signed_data = f"{timestamp}{token}".encode()
    return any(
        key
        and hmac.compare_digest(
            signature,
            hmac.new(key.encode(), signed_data, hashlib.sha256).hexdigest(),
        )
        for key in signing_keys
    )
    
    
# Webhook endpoint for Mailgun events
@csrf_exempt
def mailgun_webhook(request):
    if request.method != "POST":
        return JsonResponse(
            {"error": "POST method required"},
            status=405,
        )

    try:
        # Parse Mailgun event webhook JSON payload
        data = json.loads(request.body)

        # Safely extract signature information
        signature_data = (
            data.get("signature", {})
            if isinstance(data, dict)
            else {}
        )

        # Validate signature
        signature_valid = _is_valid_mailgun_signature(signature_data)

        # Diagnostic logging: never log the actual token, signature, or key
        email_campaign_logger.info(
            "event=mailgun_webhook.signature_check "
            "payload_is_dict=%s signature_is_dict=%s "
            "timestamp_present=%s token_present=%s "
            "signature_present=%s valid=%s",
            isinstance(data, dict),
            isinstance(signature_data, dict),
            bool(signature_data.get("timestamp"))
            if isinstance(signature_data, dict)
            else False,
            bool(signature_data.get("token"))
            if isinstance(signature_data, dict)
            else False,
            bool(signature_data.get("signature"))
            if isinstance(signature_data, dict)
            else False,
            signature_valid,
        )

        if not signature_valid:
            email_campaign_logger.warning(
                "event=mailgun_webhook.rejected reason=invalid_signature"
            )
            return JsonResponse(
                {"error": "Webhook signature is invalid."},
                status=403,
            )

        # Extract event information
        event_data = data.get("event-data", {})

        if not isinstance(event_data, dict):
            email_campaign_logger.warning(
                "event=mailgun_webhook.rejected reason=invalid_event_data"
            )
            return JsonResponse(
                {"error": "Invalid event-data payload."},
                status=400,
            )

        event = event_data.get("event", "")
        recipient = (
            event_data.get("recipient", "").strip().lower()
            if isinstance(event_data.get("recipient", ""), str)
            else ""
        )

        email_campaign_logger.info(
            "event=mailgun_webhook.received event_type=%s recipient_present=%s",
            event,
            bool(recipient),
        )

        # Mailgun event → MessageLog status
        event_status_map = {
            "accepted": MessageLog.Status.ACCEPTED,
            "delivered": MessageLog.Status.DELIVERED,
            "opened": MessageLog.Status.OPENED,
            "clicked": MessageLog.Status.CLICKED,
            "failed": MessageLog.Status.FAILED,
            "complained": MessageLog.Status.COMPLAINED,
            "unsubscribed": MessageLog.Status.UNSUBSCRIBED,
        }

        new_status = event_status_map.get(event)

        if not new_status:
            email_campaign_logger.info(
                "event=mailgun_webhook.ignored event_type=%s reason=unhandled_event",
                event,
            )
            return JsonResponse(
                {
                    "status": "ignored",
                    "event": event,
                    "message": "Event is not handled",
                }
            )

        # Process unsubscribe events
        if event == "unsubscribed":
            if not recipient:
                return JsonResponse(
                    {"error": "Unsubscribe event has no recipient."},
                    status=400,
                )

            recipient_batch_leads = BatchLead.objects.filter(
                email__iexact=recipient
            )

            tenant_ids = list(
                recipient_batch_leads.values_list(
                    "batch__tenant_id",
                    flat=True,
                ).distinct()
            )

            if len(tenant_ids) == 1:
                record_unsubscribe(
                    recipient,
                    tenant_id=tenant_ids[0],
                )

        # Match the Mailgun event to the existing email log
        message_id = (
            event_data.get("message", {})
            .get("headers", {})
            .get("message-id", "")
        )

        if isinstance(message_id, str):
            message_id = message_id.strip().strip("<>").lower()
        else:
            message_id = ""

        email_log = (
            MessageLog.objects.filter(
                channel=Channel.EMAIL,
                provider_message_id=message_id,
            ).first()
            if message_id
            else None
        )

        if not email_log:
            if event == "unsubscribed":
                email_campaign_logger.info(
                    "event=mailgun_status.received "
                    "event_type=%s status=suppressed",
                    event,
                )
                return JsonResponse(
                    {
                        "status": "suppressed",
                        "event": event,
                    }
                )

            email_campaign_logger.warning(
                "event=mailgun_status.unmatched "
                "event_type=%s message_id_present=%s",
                event,
                bool(message_id),
            )

            return JsonResponse(
                {
                    "status": "not_found",
                    "event": event,
                    "recipient": recipient,
                }
            )

        # Ensure unsubscribe is recorded against the matched tenant
        if event == "unsubscribed" and recipient:
            record_unsubscribe(
                recipient,
                tenant_id=email_log.batch_lead.batch.tenant_id,
            )

        # Do not overwrite a replied status
        if email_log.status == MessageLog.Status.REPLIED:
            email_campaign_logger.info(
                "event=mailgun_status.ignored "
                "message_log_id=%s event_type=%s reason=already_replied",
                email_log.pk,
                event,
            )

            return JsonResponse(
                {
                    "status": "unchanged",
                    "event": event,
                    "message_log_id": email_log.pk,
                    "message_status": MessageLog.Status.REPLIED,
                }
            )

        # Update the email log status
        update_fields = ["status"]
        if event == "failed":
            delivery_status = event_data.get("delivery-status", {})
            if not isinstance(delivery_status, dict):
                delivery_status = {}

            failure_reason = next(
                (
                    value.strip()
                    for value in (
                        delivery_status.get("message"),
                        delivery_status.get("description"),
                        delivery_status.get("reason"),
                        event_data.get("reason"),
                    )
                    if isinstance(value, str) and value.strip()
                ),
                "",
            )
            if not failure_reason and delivery_status.get("code"):
                failure_reason = (
                    f"Mailgun delivery failed with code "
                    f"{delivery_status['code']}."
                )

            if failure_reason:
                email_log.error = failure_reason
                update_fields.append("error")
            else:
                email_campaign_logger.warning(
                    "event=mailgun_status.failure_reason_missing message_log_id=%s",
                    email_log.pk,
                )

        email_log.status = new_status
        email_log.save(update_fields=update_fields)

        email_campaign_logger.info(
            "event=mailgun_status.updated "
            "message_log_id=%s event_type=%s status=%s",
            email_log.pk,
            event,
            new_status,
        )

        return JsonResponse(
            {
                "status": "updated",
                "event": event,
                "recipient": recipient,
                "email_log_id": email_log.id,
                "message_log_id": email_log.id,
                "message_status": new_status,
            }
        )

    except json.JSONDecodeError:
        email_campaign_logger.warning(
            "event=mailgun_webhook.rejected reason=invalid_json"
        )
        return JsonResponse(
            {
                "status": "error",
                "error": "Invalid JSON payload",
            },
            status=400,
        )

    except Exception:
        logger.exception("Mailgun webhook failed.")
        email_campaign_logger.exception(
            "event=mailgun_webhook.failed"
        )

        return JsonResponse(
            {
                "status": "error",
                "error": "Mailgun webhook processing failed.",
            },
            status=500,
        )


# webhook for inbound email replies
@csrf_exempt
def mailgun_inbound_webhook(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST method required"}, status=405)

    signature_data = {
        "timestamp": request.POST.get("timestamp", ""),
        "token": request.POST.get("token", ""),
        "signature": request.POST.get("signature", ""),
    }
    if not _is_valid_mailgun_signature(signature_data):
        email_campaign_logger.warning(
            "event=mailgun_inbound_webhook.rejected reason=invalid_signature"
        )
        return JsonResponse({"error": "Webhook signature is invalid."}, status=403)

    try:
        sender = request.POST.get("sender", "").strip().lower()
        recipient = request.POST.get("recipient", "").strip().lower()
        message_id = (
            request.POST.get("Message-Id")
            or request.POST.get("message-id")
            or ""
        ).strip() or None

        # Only auto-match replies when the sender belongs to one tenant.
        matching_batch_leads = BatchLead.objects.filter(
            email__iexact=sender
        ).select_related("batch").order_by("-batch__created_at")
        tenant_ids = list(
            matching_batch_leads.values_list("batch__tenant_id", flat=True).distinct()
        )
        if len(tenant_ids) != 1:
            email_campaign_logger.info(
                "event=reply.received matched=false reason=ambiguous_or_unknown_sender"
            )
            return JsonResponse(
                {"status": "ignored", "message": "No unique tenant match found"}
            )
        batch_lead = matching_batch_leads.first()

        reply_values = {
            "batch_lead": batch_lead,
            "tenant_id": tenant_ids[0],
            "sender_email": sender,
            "recipient_email": recipient,
            "received_at": timezone.now(),
        }
        if message_id:
            InboundReply.objects.get_or_create(
                message_id_hash=InboundReply.message_id_digest(message_id),
                defaults={**reply_values, "message_id": message_id},
            )
        else:
            InboundReply.objects.create(**reply_values)

        # Mark lead as replied
        batch_lead.replied = True
        batch_lead.replied_at = timezone.now()

        # Stop future emails
        batch_lead.save(update_fields=["replied", "replied_at"])

        # Update latest email log
        latest_log = (
            MessageLog.objects.filter(
                batch_lead=batch_lead,
                channel=Channel.EMAIL,
            )
            .order_by("-sent_at")
            .first()
        )

        if latest_log:
            latest_log.status = MessageLog.Status.REPLIED
            latest_log.save(update_fields=["status"])

        email_campaign_logger.info(
            "event=reply.received matched=true batch_id=%s batch_lead_id=%s message_log_id=%s",
            batch_lead.batch_id,
            batch_lead.pk,
            latest_log.pk if latest_log else "none",
        )
        return JsonResponse(
            {
                "status": "updated",
                "sender": sender,
                "batch_lead_id": batch_lead.id,
                "email_log_id": latest_log.id if latest_log else None,
                "message_log_id": latest_log.id if latest_log else None,
            }
        )

    except Exception:
        logger.exception("Mailgun inbound webhook processing failed.")
        email_campaign_logger.exception("event=mailgun_inbound_webhook.failed")
        return JsonResponse(
            {
                "status": "error",
                "error": "Mailgun inbound webhook processing failed.",
            },
            status=500,
        )


@csrf_exempt
def whatsapp_webhook(request):
    verify_token = getattr(settings, "WHATSAPP_VERIFY_TOKEN", "")

    if request.method == "GET":
        mode = request.GET.get("hub.mode", "")
        token = request.GET.get("hub.verify_token", "")
        challenge = request.GET.get("hub.challenge", "")
        if (
            mode == "subscribe"
            and verify_token
            and hmac.compare_digest(token, verify_token)
        ):
            return HttpResponse(challenge, content_type="text/plain")
        return JsonResponse({"error": "Webhook verification failed."}, status=403)

    if request.method != "POST":
        return JsonResponse({"error": "GET or POST method required."}, status=405)

    app_secret = getattr(settings, "WHATSAPP_APP_SECRET", "")
    signature = request.headers.get("X-Hub-Signature-256", "")
    expected_signature = (
        "sha256="
        + hmac.new(app_secret.encode(), request.body, hashlib.sha256).hexdigest()
        if app_secret
        else ""
    )
    if not expected_signature or not hmac.compare_digest(signature, expected_signature):
        return JsonResponse({"error": "Webhook signature is invalid."}, status=403)

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    status_map = {
        "sent": MessageLog.Status.SENT,
        "delivered": MessageLog.Status.DELIVERED,
        "read": MessageLog.Status.READ,
        "failed": MessageLog.Status.FAILED,
    }
    status_rank = {
        MessageLog.Status.SENT: 1,
        MessageLog.Status.FAILED: 2,
        MessageLog.Status.DELIVERED: 3,
        MessageLog.Status.READ: 4,
    }
    updated = 0
    replied = 0

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for provider_status in value.get("statuses", []):
                provider_message_id = provider_status.get("id", "")
                new_status = status_map.get(provider_status.get("status"))
                if not provider_message_id or not new_status:
                    continue
                message_log = MessageLog.objects.filter(
                    channel=Channel.WHATSAPP,
                    provider_message_id=provider_message_id,
                ).first()
                if not message_log:
                    continue
                if status_rank[new_status] < status_rank.get(message_log.status, 0):
                    continue
                errors = provider_status.get("errors", [])
                message_log.status = new_status
                message_log.error = (
                    (errors[0].get("title") or errors[0].get("message", ""))
                    if new_status == MessageLog.Status.FAILED and errors
                    else ""
                )
                message_log.save(update_fields=["status", "error"])
                updated += 1

            for inbound_message in value.get("messages", []):
                sender = re.sub(r"\D", "", inbound_message.get("from", ""))
                if not sender:
                    continue
                matching_batch_leads = (
                    BatchLead.objects.filter(
                        phone__in=[sender, f"+{sender}"],
                        replied=False,
                        message_logs__channel=Channel.WHATSAPP,
                    )
                    .distinct()
                )
                if (
                    matching_batch_leads.values(
                        "batch__tenant_id"
                    ).distinct().count()
                    != 1
                ):
                    continue
                batch_lead = matching_batch_leads.first()
                if not batch_lead:
                    continue

                try:
                    replied_at = datetime.fromtimestamp(
                        float(inbound_message.get("timestamp")),
                        tz=dt_timezone.utc,
                    )
                except (TypeError, ValueError, OSError):
                    replied_at = timezone.now()
                batch_lead.replied = True
                batch_lead.replied_at = replied_at
                batch_lead.save(update_fields=["replied", "replied_at"])

                latest_log = (
                    MessageLog.objects.filter(
                        batch_lead=batch_lead,
                        channel=Channel.WHATSAPP,
                    )
                    .order_by("-sent_at")
                    .first()
                )
                if latest_log:
                    latest_log.status = MessageLog.Status.REPLIED
                    latest_log.save(update_fields=["status"])
                replied += 1

    return JsonResponse({"status": "processed", "updated": updated, "replied": replied})


# convert to opportunity


@api_view(["POST"])
def lead_convert_to_opportunity(request, lead_id):
    lead = get_object_or_404(
        Lead.objects.filter(tenant_id=request.user.tenant_id),
        pk=lead_id,
        is_active=True,
    )

    if lead.is_opportunity:
        return Response(
            {"error": "Lead is already converted to an opportunity."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    opportunity = Opportunity.objects.create(
        lead=lead,
        company=lead.company,
        source=lead.source,
        status="PROSPECTING",
        is_converted_from_lead=True,
        converted_at=timezone.now(),
        converted_by=request.user if request.user.is_authenticated else None,
        tenant_id=lead.tenant_id,
    )

    lead.is_opportunity = True
    lead.save(update_fields=["is_opportunity", "updated_at"])

    return Response(
        {
            "message": "Lead converted to opportunity successfully",
            "opportunity_id": opportunity.id,
            "is_opportunity": lead.is_opportunity,
            "is_converted_from_lead": opportunity.is_converted_from_lead,
            "company_name": lead.company.name,
        },
        status=status.HTTP_201_CREATED,
    )

    # convert to quotaitn


def generate_quotation_number(tenant_id=None):
    year = timezone.now().year

    prefix = f"QT-{year}-"

    last_quotation = (
        Quotation.objects.filter(
            quotation_number__startswith=prefix,
            tenant_id=tenant_id,
        )
        .order_by("-id")
        .first()
    )

    if last_quotation:
        try:
            last_number = int(last_quotation.quotation_number.replace(prefix, ""))
        except ValueError:
            last_number = 0
    else:
        last_number = 0

    return f"{prefix}{last_number + 1:04d}"


class NextQuotationNumberView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(
            {
                "quotation_number": generate_quotation_number(
                    request.user.tenant_id
                )
            }
        )


class ConvertOpportunityToQuotationView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        opportunity = (
            _tenant_queryset(Opportunity.objects.prefetch_related("modules")
            .select_related("company", "lead")
            .filter(id=pk, is_active=True), request)
            .first()
        )

        if opportunity is None:
            return Response(
                {"detail": "Opportunity not found."}, status=status.HTTP_404_NOT_FOUND
            )

        modules = list(opportunity.modules.all().order_by("module_number"))
        if not modules:
            return Response(
                {"detail": "Cannot convert opportunity without modules."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if opportunity.quotations.filter(
            status__in=["DRAFT", "SENT", "APPROVED", "REVISION"]
        ).exists():
            return Response(
                {"detail": "An active quotation already exists for this opportunity."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_items = request.data.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return Response(
                {"detail": "At least one module item is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        module_map = {module.id: module for module in modules}
        submitted_by_module = {}

        for index, raw_item in enumerate(raw_items, start=1):
            if not isinstance(raw_item, dict):
                return Response(
                    {"detail": f"Item {index} is invalid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            module_id = raw_item.get("module")
            amount_value = raw_item.get("amount")

            if module_id in (None, ""):
                return Response(
                    {"detail": f"Item {index} is missing a module reference."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                module_id = int(module_id)
            except (TypeError, ValueError):
                return Response(
                    {"detail": f"Item {index} has an invalid module id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if module_id not in module_map:
                return Response(
                    {
                        "detail": f"Module {module_id} does not belong to this opportunity."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if module_id in submitted_by_module:
                return Response(
                    {"detail": f"Module {module_id} was submitted more than once."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if amount_value in (None, ""):
                return Response(
                    {"detail": f"Amount is required for module {module_id}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                amount = Decimal(str(amount_value))
            except InvalidOperation:
                return Response(
                    {"detail": f"Amount for module {module_id} must be numeric."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if amount < 0:
                return Response(
                    {"detail": f"Amount for module {module_id} cannot be negative."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            submitted_by_module[module_id] = amount

        missing_modules = [
            module.id for module in modules if module.id not in submitted_by_module
        ]
        if missing_modules:
            return Response(
                {"detail": "All opportunity modules must be included in the request."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company = opportunity.company
        company_id = request.data.get("company_id")
        if company_id not in (None, ""):
            try:
                company_id = int(company_id)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Select a valid company."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            company = Company.objects.filter(
                pk=company_id,
                tenant_id=request.user.tenant_id,
                is_active=True,
            ).first()
            if company is None:
                return Response(
                    {"detail": "The selected company was not found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if opportunity.company_id != company.id:
                opportunity.company = company
                opportunity.save(update_fields=["company", "updated_at"])
        elif opportunity.company is None:
            return Response(
                {"detail": "Select a company before converting."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        quotation = Quotation.objects.create(
            quotation_number=generate_quotation_number(request.user.tenant_id),
            quotation_date=timezone.now().date(),
            opportunity=opportunity,
            company=company,
            project_name=(opportunity.project_name or "").strip(),
            status="DRAFT",
            discount=Decimal("0.00"),
            tax_type="",
            tax_percentage=Decimal("0.00"),
            packing_charges=Decimal("0.00"),
            terms_conditions="",
            delivery_timeline="",
            created_by=request.user,
            tenant_id=opportunity.tenant_id,
        )

        subtotal = Decimal("0.00")
        for module in modules:
            amount = submitted_by_module[module.id]
            QuotationItem.objects.create(
                quotation=quotation,
                module=module,
                description=module.description or module.module_name,
                amount=amount,
            )
            subtotal += amount

        quotation.subtotal = subtotal
        quotation.taxable_amount = subtotal
        quotation.tax_amount = Decimal("0.00")
        quotation.cgst_amount = Decimal("0.00")
        quotation.sgst_amount = Decimal("0.00")
        quotation.igst_amount = Decimal("0.00")
        quotation.total_amount = subtotal
        quotation.save()

        serializer = QuotationSerializer(quotation)
        return Response(
            {
                "message": "Opportunity converted to quotation successfully.",
                "quotation": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )
