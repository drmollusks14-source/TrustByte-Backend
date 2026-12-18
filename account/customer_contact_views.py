import csv
import html
import re
from datetime import timedelta

from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from data.guest_utils import normalize_guest_phone
from data.models import Order as DataOrder

from .models import SiteSettings, Transaction, User


ALLOWED_ROLES = (User.Role.ADMIN, User.Role.AGENT, User.Role.SUB_AGENT)
ACTIVITY_FILTERS = {"ALL", "ACTIVE", "INACTIVE"}
EXPORT_FORMATS = {"csv", "word"}
EXPORT_SCOPES = {"full", "contacts"}
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 200


def _scope_orders(queryset, user):
    if user.role == User.Role.ADMIN:
        return queryset
    if user.role == User.Role.AGENT:
        return queryset.filter(
            Q(agent=user)
            | Q(sub_agent__agent_profile__parent_agent__user=user)
        )
    return queryset.filter(sub_agent=user)


def _normalise_contact(value):
    normalised = normalize_guest_phone(value)
    return normalised if normalised else None


def _qualifying_data_orders(user):
    queryset = (
        DataOrder.objects.filter(
            payment_status=Transaction.Status.COMPLETED,
            refunded_at__isnull=True,
        )
        .exclude(status=DataOrder.Status.FAILED)
        .values(
            "customer_id",
            "customer__phone_number",
            "customer__date_joined",
            "recipient_phone",
            "created_at",
        )
        .order_by()
    )
    return _scope_orders(queryset, user).distinct()


def _new_contact(phone_number):
    return {
        "phone_number": phone_number,
        "customer_type": "GUEST",
        "order_count": 0,
        "data_order_count": 0,
        "date_joined": None,
        "first_purchase_at": None,
        "last_purchase_at": None,
    }


def _add_registered_user(contacts, phone_number, date_joined):
    phone_number = _normalise_contact(phone_number)
    if not phone_number:
        return

    row = contacts[phone_number]
    row["customer_type"] = "REGISTERED"
    if date_joined is not None and (
        row["date_joined"] is None or date_joined < row["date_joined"]
    ):
        row["date_joined"] = date_joined


def _add_order(contacts, phone_number, purchased_at, source, date_joined=None):
    phone_number = _normalise_contact(phone_number)
    if not phone_number or purchased_at is None:
        return

    row = contacts[phone_number]
    row["order_count"] += 1
    row[f"{source}_order_count"] += 1
    if row["first_purchase_at"] is None or purchased_at < row["first_purchase_at"]:
        row["first_purchase_at"] = purchased_at
    if row["last_purchase_at"] is None or purchased_at > row["last_purchase_at"]:
        row["last_purchase_at"] = purchased_at

    if date_joined is not None:
        row["customer_type"] = "REGISTERED"
        if row["date_joined"] is None or date_joined < row["date_joined"]:
            row["date_joined"] = date_joined


def _build_contacts(user, inactivity_days):
    class ContactMap(dict):
        def __missing__(self, key):
            value = _new_contact(key)
            self[key] = value
            return value

    contacts = ContactMap()

    # The platform admin owns the registration directory and should see every
    # registered contact, including accounts that have not purchased yet.
    # Seller reports remain order-scoped so one store cannot discover users
    # who have never interacted with it.
    if user.role == User.Role.ADMIN:
        registered_users = (
            User.objects.exclude(phone_number="")
            .values("phone_number", "date_joined")
            .order_by()
        )
        for registered_user in registered_users.iterator(chunk_size=1000):
            _add_registered_user(
                contacts,
                registered_user["phone_number"],
                registered_user["date_joined"],
            )

    for order in _qualifying_data_orders(user).iterator(chunk_size=1000):
        is_registered = bool(order["customer_id"])
        _add_order(
            contacts,
            (
                order["customer__phone_number"]
                if is_registered
                else order["recipient_phone"]
            ),
            order["created_at"],
            "data",
            order["customer__date_joined"] if is_registered else None,
        )

    cutoff_at = timezone.now() - timedelta(days=inactivity_days)
    rows = []
    for row in contacts.values():
        last_purchase_at = row["last_purchase_at"]
        row["activity_status"] = (
            "ACTIVE"
            if last_purchase_at is not None and last_purchase_at >= cutoff_at
            else "INACTIVE"
        )
        if row["customer_type"] == "REGISTERED":
            row["joined_or_first_purchase_at"] = row["date_joined"]
            row["joined_or_first_purchase_type"] = "DATE_JOINED"
        else:
            row["joined_or_first_purchase_at"] = row["first_purchase_at"]
            row["joined_or_first_purchase_type"] = "FIRST_PURCHASE"
        rows.append(row)

    rows.sort(
        key=lambda row: (
            row["last_purchase_at"] is None,
            -row["last_purchase_at"].timestamp()
            if row["last_purchase_at"] is not None
            else 0,
            row["phone_number"],
        )
    )
    return rows, cutoff_at


def _as_positive_int(raw_value, default, maximum=None):
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return default
    value = max(1, value)
    return min(value, maximum) if maximum else value


def _iso(value):
    return value.isoformat() if value is not None else None


def _serialise_row(row):
    return {
        "phone_number": row["phone_number"],
        "customer_type": row["customer_type"],
        "order_count": row["order_count"],
        "data_order_count": row["data_order_count"],
        "joined_or_first_purchase_at": _iso(row["joined_or_first_purchase_at"]),
        "joined_or_first_purchase_type": row["joined_or_first_purchase_type"],
        "last_purchase_at": _iso(row["last_purchase_at"]),
        "activity_status": row["activity_status"],
    }


def _csv_response(rows, contacts_only=False):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        'attachment; filename="trustbyte-customer-contacts.csv"'
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    if contacts_only:
        writer.writerow([row["phone_number"] for row in rows])
        response["Cache-Control"] = "private, no-store"
        patch_vary_headers(response, ["Authorization"])
        return response

    writer.writerow(
        [
            "Phone number",
            "Customer type",
            "Total orders",
            "Data orders",
            "Date joined / first purchase",
            "Last purchase",
            "Activity status",
        ]
    )
    for row in rows:
        writer.writerow(
            [
                row["phone_number"],
                row["customer_type"],
                row["order_count"],
                row["data_order_count"],
                _iso(row["joined_or_first_purchase_at"]),
                _iso(row["last_purchase_at"]),
                row["activity_status"],
            ]
        )
    response["Cache-Control"] = "private, no-store"
    patch_vary_headers(response, ["Authorization"])
    return response


def _word_response(rows, contacts_only=False):
    if contacts_only:
        body = html.escape(", ".join(row["phone_number"] for row in rows))
        content = f"<p>{body}</p>"
    else:
        headings = (
            "Phone number",
            "Customer type",
            "Total orders",
            "Data orders",
            "Date joined / first purchase",
            "Last purchase",
            "Activity status",
        )
        header_html = "".join(f"<th>{html.escape(label)}</th>" for label in headings)
        row_html = []
        for row in rows:
            values = (
                row["phone_number"],
                row["customer_type"],
                row["order_count"],
                row["data_order_count"],
                _iso(row["joined_or_first_purchase_at"]) or "",
                _iso(row["last_purchase_at"]) or "",
                row["activity_status"],
            )
            cells = "".join(
                f"<td>{html.escape(str(value))}</td>" for value in values
            )
            row_html.append(f"<tr>{cells}</tr>")
        content = (
            "<h1>TrustByte customer contacts</h1>"
            f"<table><thead><tr>{header_html}</tr></thead>"
            f"<tbody>{''.join(row_html)}</tbody></table>"
        )

    document = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<style>body{font-family:Arial,sans-serif;font-size:10pt;}"
        "table{border-collapse:collapse;width:100%;}"
        "th,td{border:1px solid #999;padding:5px;text-align:left;}"
        "th{background:#eee;}</style></head>"
        f"<body>{content}</body></html>"
    )
    response = HttpResponse(
        document,
        content_type="application/msword; charset=utf-8",
    )
    response["Content-Disposition"] = (
        'attachment; filename="trustbyte-customer-contacts.doc"'
    )
    response["Cache-Control"] = "private, no-store"
    patch_vary_headers(response, ["Authorization"])
    return response


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def customer_contacts_view(request):
    """Return a privacy-limited customer activity contact report."""
    if request.user.role not in ALLOWED_ROLES:
        return Response(
            {
                "status": "error",
                "message": (
                    "Customer contacts are available to admins, agents, "
                    "and sub-agents only."
                ),
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    activity_filter = request.query_params.get("activity", "ALL").upper()
    if activity_filter not in ACTIVITY_FILTERS:
        return Response(
            {"status": "error", "message": "Unknown activity filter."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    inactivity_days = SiteSettings.get_settings().customer_inactivity_days
    rows, cutoff_at = _build_contacts(request.user, inactivity_days)

    search = request.query_params.get("search", "").strip()
    if search:
        digits = re.sub(r"\D", "", search)
        rows = [
            row
            for row in rows
            if digits and digits in re.sub(r"\D", "", row["phone_number"])
        ]

    summary = {
        "total": len(rows),
        "active": sum(row["activity_status"] == "ACTIVE" for row in rows),
        "inactive": sum(row["activity_status"] == "INACTIVE" for row in rows),
    }
    filtered_rows = (
        rows
        if activity_filter == "ALL"
        else [row for row in rows if row["activity_status"] == activity_filter]
    )

    export_format = request.query_params.get("export", "").lower()
    export_scope = request.query_params.get("scope", "full").lower()
    if export_format:
        if export_format not in EXPORT_FORMATS:
            return Response(
                {"status": "error", "message": "Unknown export format."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if export_scope not in EXPORT_SCOPES:
            return Response(
                {"status": "error", "message": "Unknown export scope."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        contacts_only = export_scope == "contacts"
        if export_format == "word":
            return _word_response(filtered_rows, contacts_only=contacts_only)
        return _csv_response(filtered_rows, contacts_only=contacts_only)

    page_size = _as_positive_int(
        request.query_params.get("page_size"),
        DEFAULT_PAGE_SIZE,
        MAX_PAGE_SIZE,
    )
    page = _as_positive_int(request.query_params.get("page"), 1)
    total_count = len(filtered_rows)
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    page = min(page, total_pages)
    start = (page - 1) * page_size
    page_rows = filtered_rows[start:start + page_size]

    response = Response(
        {
            "status": "success",
            "count": total_count,
            "data": [_serialise_row(row) for row in page_rows],
            "summary": summary,
            "inactivity_days": inactivity_days,
            "cutoff_at": _iso(cutoff_at),
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    )
    response["Cache-Control"] = "private, no-store"
    patch_vary_headers(response, ["Authorization"])
    return response
