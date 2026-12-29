"""Closed registry and execution gate for trusted business operations.

The module deliberately exposes operations, not SQL, tables, endpoints or
connections.  Identity, permissions and risk are reloaded from backend-owned
state for every execution.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import inspect
import json
import logging
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from pathlib import Path
import order_write
import invoice_amendment
import fulfillment_operations
import packing_history
import shipment_read
import payment_reminders
import search_analytics
import agent_conversation
import business_query
import business_read_models
import dashboard_read
import invoice_payment_operations
import internal_approval as approvals
from cash_flow_module import (
    CASHFLOW_READ_OPERATION, business_read as cashflow_business_read,
    cash_flow_overdue_invoices, invoice_sales_units,
)
from inventory_analytics import build_replenishment_analysis, recommended_replenishments
from fulfillment_readiness import calculate_fulfillment_readiness, customer_shipping_options
from internal_audit import (
    CONFLICT, DENIED, FAILED, NOOP, PENDING_APPROVAL, SUCCESS,
    current_correlation_id, record_audit_event, sanitize_audit_data,
    sanitize_audit_text,
)
from internal_rbac import ACTOR_TYPES, DENY as PERMISSION_DENY, ActorContext, load_actor_context


IDEMPOTENCY_NONE = "NONE"
IDEMPOTENCY_OPTIONAL = "OPTIONAL"
IDEMPOTENCY_REQUIRED = "REQUIRED"
IDEMPOTENCY_MODES = frozenset({IDEMPOTENCY_NONE, IDEMPOTENCY_OPTIONAL, IDEMPOTENCY_REQUIRED})

EXECUTION_STATUSES = frozenset({
    "CREATED", "PENDING_APPROVAL", "AUTHORIZED", "RUNNING",
    "SUCCESS", "FAILED", "CONFLICT", "DENIED",
})
TERMINAL_STATUSES = frozenset({"SUCCESS", "FAILED", "CONFLICT", "DENIED"})
SAFE_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{1,200}")
MAX_PRODUCT_SEARCH_RESULTS = 50
MAX_BUSINESS_SEARCH_RESULTS = 50
IDEMPOTENT_REPLAY_WAIT_SECONDS = 5.0
GENERIC_READ_OPERATIONS = frozenset({"business.describe_schema", "business.query"})
HIGH_LEVEL_READ_OPERATIONS = business_read_models.READ_OPERATIONS
DIRECT_READ_RESULT_OPERATIONS = GENERIC_READ_OPERATIONS | HIGH_LEVEL_READ_OPERATIONS | {
    packing_history.OPERATION, shipment_read.OPERATION, payment_reminders.READ,
    search_analytics.OPERATION,
    CASHFLOW_READ_OPERATION, "dashboard.read",
    "orders.customer_shipping_options",
    'inventory.count.summary', 'inventory.count.history',
}
CAPABILITY_CONTRACTS = {
    shipment_read.OPERATION: {
        'implemented': True, 'authoritative_source': 'shipment_then_complete_invoice',
        'empty_or_missing': 'SUCCESS_with_empty_shipments',
        'incomplete': 'SUCCESS_with_explicit_issues', 'permission_denied': 'DENIED_PERMISSION_DENIED',
    },
    packing_history.OPERATION: {
        "implemented": True,
        "authoritative_source": "packing_allocation_snapshot",
        "empty_or_missing": "PACKING_HISTORY_NOT_FOUND",
        "incomplete": "SUCCESS_with_complete_false_or_PACKING_HISTORY_INCOMPLETE",
        "permission_denied": "DENIED_PERMISSION_DENIED",
        "document_required": False,
    },
    payment_reminders.READ: {
        "implemented": True,
        "authoritative_source": "payment_reminder_attempts",
        "empty_or_missing": "SUCCESS_with_empty_attempts_or_INVOICE_NOT_FOUND",
        "permission_denied": "DENIED_PERMISSION_DENIED",
    },
    payment_reminders.WRITE: {
        "implemented": True,
        "approval_required": True,
        "side_effect": "existing_invoice_email_mechanism",
        "success_state_change": "payment_reminder_flag_after_confirmed_send",
        "permission_denied": "DENIED_PERMISSION_DENIED",
    },
    search_analytics.OPERATION: {
        "implemented": True,
        "authoritative_source": "search_analytics_records_shared_projection",
        "empty_or_missing": "SUCCESS_with_empty_results",
        "permission_denied": "DENIED_PERMISSION_DENIED",
    },
    CASHFLOW_READ_OPERATION: {
        "implemented": True,
        "authoritative_source": "cash_flow_panel_calculator",
        "empty_or_missing": "SUCCESS_with_empty_sources",
        "permission_denied": "DENIED_PERMISSION_DENIED",
        "daily_balance_timeline": False,
    },
}
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
logger = logging.getLogger(__name__)

# Data access stays outside operation handlers. The application injects a
# per-operation freshness provider; this module never imports the Flask app.
_freshness_provider: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None
_voice_inventory_refresh: Callable[[int], None] | None = None
_write_success_observer: Callable[[str, Mapping[str, Any]], None] | None = None

FRESHNESS_GROUP_BY_OPERATION = {
    shipment_read.OPERATION: 'shipment',
    packing_history.OPERATION: 'shipment',
    "business.query": "inventory",
    "business.orders.state": "orders_state", "business.inventory.state": "inventory_state",
    "business.finance.state": "finance_state", "business.deliveries.state": "deliveries_state",
    "business.daily.state": "daily_state",
    "dashboard.read": "dashboard",
    "inventory.product.search": "inventory", "inventory.product.get": "inventory", "inventory.summary": "inventory",
    "inventory.replenishment.ranking": "inventory",
    "orders.search": "orders", "orders.get": "orders", "orders.summary": "orders",
    "orders.fulfillment.readiness": "fulfillment",
    "orders.customer_shipping_options": "fulfillment",
    "inventory.count.get_expected": "inventory", "inventory.count.summary": "inventory",
    "orders.packing.check": "fulfillment",
    "customers.search": "customers", "customers.get": "customers",
    "invoices.search": "invoices", "invoices.get": "invoices", "invoices.overdue": "invoices",
    "china.orders.summary": "china", "china.orders.search": "china", "china.orders.get": "china",
    "business.sales.summary": "sales",
}


def configure_freshness(
    provider: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None,
) -> None:
    """Install the application-owned source-of-truth freshness boundary."""
    global _freshness_provider
    _freshness_provider = provider


def configure_voice_inventory_refresh(provider: Callable[[int], None] | None) -> None:
    """One-product freshness boundary used only by the trusted voice count path."""
    global _voice_inventory_refresh
    _voice_inventory_refresh = provider


def configure_write_success_observer(
    observer: Callable[[str, Mapping[str, Any]], None] | None,
) -> None:
    """Notify the application after a local WRITE transaction has committed."""
    global _write_success_observer
    _write_success_observer = observer


@dataclass(frozen=True)
class BusinessOperationDefinition:
    operation_name: str
    operation_version: int
    description: str
    required_permission: str
    risk_level: str
    approval_requirement: str
    actor_types_allowed: frozenset[str]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    idempotency_requirement: str
    audit_policy: str
    read_only: bool
    enabled: bool = True
    additional_required_permissions: tuple[str, ...] = ()

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_.]{2,127}", self.operation_name):
            raise ValueError("Nieprawidłowa stabilna nazwa Business Operation")
        if self.operation_version < 1:
            raise ValueError("operation_version musi być dodatnie")
        if self.risk_level not in approvals.RISK_LEVELS:
            raise ValueError("Nieprawidłowy risk level")
        if self.idempotency_requirement not in IDEMPOTENCY_MODES:
            raise ValueError("Nieprawidłowy tryb idempotency")
        if not self.actor_types_allowed or not self.actor_types_allowed <= ACTOR_TYPES:
            raise ValueError("Nieprawidłowe actor_types_allowed")


@dataclass(frozen=True)
class OperationResult:
    status: str
    data: Any
    operation: str
    operation_version: int
    execution_id: str
    request_id: str
    correlation_id: str
    approval_id: str = ""
    error_code: str = ""
    safe_error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ControlledOperationError(RuntimeError):
    def __init__(self, error_code: str, safe_message: str, *, status: str = FAILED):
        self.error_code = error_code
        self.safe_message = sanitize_audit_text(safe_message)
        self.status = status
        super().__init__(self.safe_message)


PRODUCT_GET_INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["product_id"],
    "properties": {"product_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
                   "include_image": {"type":"boolean"}},
}
PRODUCT_GET_OUTPUT = {
    "type": "object",
    "required": ["ok", "id", "sku", "model", "ean", "name", "stock", "ordered_quantity", "incoming_quantity", "available_for_customers", "image_requested"],
    "properties": {
        "ok": {"type": "boolean"}, "id": {"type": "integer"},
        "sku": {"type": "string"}, "model": {"type": ["string", "null"]},
        "ean": {"type": ["string", "null"]}, "name": {"type": ["string", "null"]},
        "stock": {"type": "integer"}, "ordered_quantity":{"type":"integer"},
        "incoming_quantity":{"type":"integer"}, "available_for_customers":{"type":"integer"},
        "image_requested":{"type":"boolean"},
    },
}
PRODUCT_SEARCH_INPUT = {
    "type": "object", "additionalProperties": False, "required": ["query"],
    "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 120},
                   "include_image":{"type":"boolean"},
                   "physical_only":{"type":"boolean"}},
}
_PRODUCT_FIELDS = {
    "type": "object", "additionalProperties": False,
    "required": ["id", "sku", "model", "name", "stock"],
    "properties": {
        "id": {"type": "integer"}, "sku": {"type": "string"},
        "model": {"type": ["string", "null"]}, "name": {"type": ["string", "null"]},
        "stock": {"type": "integer"}, "ordered_quantity":{"type":"integer"},
        "incoming_quantity":{"type":"integer"}, "available_for_customers":{"type":"integer"},
        "image_requested":{"type":"boolean"},
    },
}
PRODUCT_SEARCH_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "query", "candidates", "count", "truncated"],
    "properties": {
        "ok": {"type": "boolean"}, "query": {"type": "string"},
        "candidates": {"type": "array", "maxItems": MAX_PRODUCT_SEARCH_RESULTS, "items": _PRODUCT_FIELDS},
        "count": {"type": "integer"}, "truncated": {"type": "boolean"},
    },
}

_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_BUSINESS_SEARCH_RESULTS}
_QUERY = {"type": "string", "minLength": 1, "maxLength": 160}
_DATE = {"type": "string", "minLength": 10, "maxLength": 10}
_PERIOD = {"type": "string", "enum": [
    "all", "today", "yesterday", "this_week", "this_month", "previous_month", "custom",
]}
_ORDER_SUMMARY_PERIOD = {"type": "string", "enum": [
    "all", "today", "yesterday", "this_week", "this_month", "previous_month",
    "last_7_days", "last_30_days", "custom",
]}
_SEARCH_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "product_id": {"type": "integer", "minimum": 1, "maximum": 9223372036854775807},
        "query": _QUERY, "status": {"type": "string", "minLength": 1, "maxLength": 64},
        "period": _PERIOD, "date_from": _DATE, "date_to": _DATE, "limit": _LIMIT,
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
    },
}
ORDER_SEARCH_INPUT = {**_SEARCH_INPUT, 'properties': {**_SEARCH_INPUT['properties'],
    'date_field': {'type':'string', 'enum':['created_at','packed_at','shipped_at']}}}
_GET_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "number": _QUERY,
    },
}
ORDER_GET_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "number": _QUERY, "latest": {"type": "boolean"},
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
    },
}
ORDER_SUMMARY_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "period": _ORDER_SUMMARY_PERIOD, "date_from": _DATE, "date_to": _DATE,
        "status": {"type": "string", "minLength": 1, "maxLength": 64},
    },
}
_ORDER_CURRENCY_SUMMARY = {
    "type": "object", "additionalProperties": False,
    "required": ["currency", "total_net", "total_gross"],
    "properties": {
        "currency": {"type": "string"}, "total_net": {"type": ["integer", "number"]},
        "total_gross": {"type": ["integer", "number"]},
    },
}
_ORDER_STATUS_SUMMARY = {
    "type": "object", "additionalProperties": False,
    "required": ["status", "order_count", "total_units"],
    "properties": {
        "status": {"type": "string"}, "order_count": {"type": "integer"},
        "total_units": {"type": "integer"},
    },
}
ORDER_SUMMARY_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "date_from", "date_to", "order_count", "total_units", "by_currency", "statuses"],
    "properties": {
        "ok": {"type": "boolean"}, "date_from": {"type": ["string", "null"]},
        "date_to": {"type": ["string", "null"]}, "order_count": {"type": "integer"},
        "total_units": {"type": "integer"},
        "by_currency": {"type": "array", "maxItems": 20, "items": _ORDER_CURRENCY_SUMMARY},
        "statuses": {"type": "array", "maxItems": 100, "items": _ORDER_STATUS_SUMMARY},
    },
}
INVOICE_GET_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "number": _QUERY, "latest": {"type": "boolean"},
    },
}
_RESULTS_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "results", "count", "truncated"],
    "properties": {
        "ok": {"type": "boolean"}, "results": {"type": "array", "maxItems": MAX_BUSINESS_SEARCH_RESULTS},
        "count": {"type": "integer"}, "truncated": {"type": "boolean"},
    },
}
INVOICE_OVERDUE_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "results", "count", "truncated", "totals_by_currency", "customer_count", "customers"],
    "properties": {
        "ok": {"type": "boolean"}, "results": {"type": "array", "maxItems": MAX_BUSINESS_SEARCH_RESULTS},
        "count": {"type": "integer"}, "truncated": {"type": "boolean"},
        "totals_by_currency": {"type": "object"},
        "customer_count": {"type": "integer"}, "customers": {"type": "array", "maxItems": MAX_BUSINESS_SEARCH_RESULTS},
    },
}
_DETAIL_OUTPUT = {
    "type": "object", "additionalProperties": False, "required": ["ok", "record"],
    "properties": {"ok": {"type": "boolean"}, "record": {"type": "object"}},
}
INVOICE_SEARCH_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "query": _QUERY,
        "payment_status": {"type": "string", "enum": ["all", "paid", "unpaid", "overdue"]},
        "date_field": {"type": "string", "enum": ["issue_date", "due_date"]},
        "period": _PERIOD, "date_from": _DATE, "date_to": _DATE, "limit": _LIMIT,
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
    },
}
INVOICE_OVERDUE_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "query": _QUERY, "as_of": _DATE, "limit": _LIMIT,
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
    },
}
CUSTOMER_SEARCH_INPUT = {
    "type": "object", "additionalProperties": False, "required": ["query"],
    "properties": {"query": _QUERY, "limit": _LIMIT},
}
CUSTOMER_GET_INPUT = {
    "type": "object", "additionalProperties": False, "required": ["customer_id"],
    "properties": {"customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807}},
}
SALES_SUMMARY_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "period": _ORDER_SUMMARY_PERIOD, "date_from": _DATE, "date_to": _DATE,
    },
}
SALES_SUMMARY_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "date_from", "date_to", "order_count", "invoice_count", "by_currency", "top_customers"],
    "properties": {
        "ok": {"type": "boolean"}, "date_from": {"type": ["string", "null"]},
        "date_to": {"type": ["string", "null"]}, "order_count": {"type": "integer"},
        "invoice_count": {"type": "integer"}, "by_currency": {"type": "array", "maxItems": 20},
        "top_customers": {"type": "array", "maxItems": 20},
        "invoice_units": {"type": "integer"},
        "quantity_basis": {"type": "string"},
        "customer_count": {"type": "integer"},
        "ranking_truncated": {"type": "boolean"},
        "top_customers_by_units": {"type": "array", "maxItems": 20},
    },
}
INVENTORY_SUMMARY_INPUT = {"type": "object", "additionalProperties": False, "properties": {}}
INVENTORY_SUMMARY_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "product_count", "stock_units", "available_units", "reserved_units", "incoming_units"],
    "properties": {
        "ok": {"type": "boolean"}, "product_count": {"type": "integer"},
        "stock_units": {"type": "integer"}, "available_units": {"type": "integer"},
        "reserved_units": {"type": "integer"}, "incoming_units": {"type": "integer"},
    },
}
REPLENISHMENT_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {"limit": _LIMIT, "include_all": {"type": "boolean"}},
}
REPLENISHMENT_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "results", "count", "truncated"],
    "properties": {"ok": {"type": "boolean"}, "results": {"type": "array"},
                   "count": {"type": "integer"}, "truncated": {"type": "boolean"}},
}
CHINA_SUMMARY_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {"scope": {"type": "string", "enum": ["active", "all", "arrived"]}},
}
CHINA_SUMMARY_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "scope", "order_count", "item_units", "by_status", "packages_by_status", "pieces_by_status", "pieces_excluding_planned"],
    "properties": {
        "ok": {"type": "boolean"}, "scope": {"type": "string"},
        "order_count": {"type": "integer"}, "item_units": {"type": "integer"},
        "by_status": {"type": "object"}, "packages_by_status": {"type": "object"},
        "pieces_by_status": {"type": "object"}, "pieces_excluding_planned": {"type": "integer"},
    },
}
FULFILLMENT_READINESS_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {"order_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807}, "limit": _LIMIT},
}
FULFILLMENT_READINESS_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "results", "count", "ready_count", "truncated"],
    "properties": {"ok": {"type": "boolean"}, "results": {"type": "array", "maxItems": MAX_BUSINESS_SEARCH_RESULTS},
                   "count": {"type": "integer"}, "ready_count": {"type": "integer"}, "truncated": {"type": "boolean"}},
}
CUSTOMER_SHIPPING_OPTIONS_INPUT = {
    "type": "object", "additionalProperties": False, "required": ["customer"],
    "properties": {"customer": {"type": "string", "minLength": 2, "maxLength": 160},
                   "limit": _LIMIT},
}
CUSTOMER_SHIPPING_OPTIONS_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "customer", "ambiguous", "matches", "orders", "truncated"],
    "properties": {"ok": {"type": "boolean"}, "customer": {"type": "string"},
                   "ambiguous": {"type": "boolean"},
                   "matches": {"type": "array", "items": {"type": "string"}},
                   "orders": {"type": "array", "items": {"type": "object"}},
                   "truncated": {"type": "boolean"},
                   "stock_basis": {"type": "string"}},
}
PACKING_HISTORY_INPUT = {
    "type": "object", "additionalProperties": False, "properties": {
        "batch_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "order_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "order_number": {"type": "string", "minLength": 1, "maxLength": 80},
        "customer_id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
        "customer": {"type": "string", "minLength": 1, "maxLength": 160},
        "today": {"type": "boolean"},
        "date": {"type": "string", "minLength": 10, "maxLength": 10},
        "latest": {"type": "boolean"},
        "current": {"type": "boolean"},
        "invoice_id": {"type": "integer", "minimum": 1},
        "packing_list_key": {"type": "string", "minLength": 1, "maxLength": 80},
        "mode": {"type": "string", "enum": ["current", "historical", "shipment"]},
    },
}
_PACKING_HISTORY_ALLOCATION = {
    "type": "object", "additionalProperties": False,
    "required": ["order_item_id", "order_id", "order_number", "sku", "model_name", "note", "packed_qty"],
    "properties": {
        "order_item_id": {"type": "integer"}, "order_id": {"type": "integer"},
        "order_number": {"type": "string"}, "sku": {"type": "string"},
        "model_name": {"type": "string"}, "note": {"type": "string"},
        "packed_qty": {"type": "integer"},
    },
}
PACKING_HISTORY_OUTPUT = {
    "type": "object", "additionalProperties": False,
    "required": ["ok", "batch_id", "created_at", "order_ids", "allocations",
                 "total_lines", "total_qty", "document_id", "document_path",
                 "document_available", "document_verified", "complete",
                 "incomplete_fields", "history_source", "customer"],
    "properties": {
        "ok": {"type": "boolean"}, "batch_id": {"type": "integer"},
        "created_at": {"type": "string"},
        "order_ids": {"type": "array", "maxItems": 500, "items": {"type": "integer"}},
        "allocations": {"type": "array", "maxItems": 500, "items": _PACKING_HISTORY_ALLOCATION},
        "total_lines": {"type": "integer"}, "total_qty": {"type": "integer"},
        "document_id": {"type": ["integer", "null"]}, "document_path": {"type": "string"},
        "document_available": {"type": "boolean"},
        "document_verified": {"type": "boolean"},
        "complete": {"type": "boolean"},
        "incomplete_fields": {"type": "array", "items": {"type": "string"}},
        "history_source": {"type": "string"},
        "invoice_id": {"type": ["integer", "null"]},
        "packing_list_id": {"type": ["integer", "null"]},
        "packing_list_key": {"type": "string"},
        "shipment_confirmed": {"type": "boolean"},
        "shipment_key": {"type": "string"},
        "confirmed_at": {"type": "string"},
        "orders": {"type": "array", "maxItems": 500},
        "all_items": {"type": "array", "maxItems": 500},
        "total_units": {"type": "integer"},
        "document_type": {"type": "string"},
        "verified": {"type": "boolean"},
        "source": {"type": "string"},
        "shipments": {"type": "array", "maxItems": 100},
        "fallback_order_ids": {"type": "array", "maxItems": 500, "items": {"type": "integer"}},
        "customer": {
            "type":"object", "additionalProperties":False,
            "required":["id","name","email"],
            "properties": {
                "id":{"type":["integer","null"]},
                "name":{"type":"string"}, "email":{"type":"string"},
            },
        },
    },
}
CHINA_SEARCH_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "query": _QUERY, "status": {"type": "string", "enum": ["planned", "ordered", "shipped", "arrived", "problem"]},
        "supplier": {"type": "string", "minLength": 1, "maxLength": 160}, "date_from": _DATE, "date_to": _DATE,
        "active_only": {"type": "boolean"}, "delivery_stage": {"type": "string", "minLength": 1, "maxLength": 120}, "limit": _LIMIT,
    },
}
CHINA_SEARCH_OUTPUT = {
    "type": "object", "additionalProperties": False, "required": ["ok", "results", "count", "truncated"],
    "properties": {"ok": {"type": "boolean"}, "results": {"type": "array", "maxItems": MAX_BUSINESS_SEARCH_RESULTS},
                   "count": {"type": "integer"}, "truncated": {"type": "boolean"}},
}
CHINA_GET_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {"id": {"type": "integer", "minimum": 1, "maximum": 9_223_372_036_854_775_807},
                   "number": {"type": "string", "minLength": 1, "maxLength": 160}},
}
CHINA_GET_OUTPUT = {"type": "object", "additionalProperties": False, "required": ["ok", "record"],
                    "properties": {"ok": {"type": "boolean"}, "record": {"type": "object"}}}
PILOT_INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["resource_id", "expected_version", "amount"],
    "properties": {
        "resource_id": {"type": "string", "format": "uuid", "maxLength": 64},
        "expected_version": {"type": "integer", "minimum": 1, "maximum": 2_147_483_647},
        "amount": {"type": "integer", "minimum": -1_000_000_000, "maximum": 1_000_000_000},
    },
}
PILOT_OUTPUT = {
    "type": "object",
    "required": ["resource_id", "version", "amount"],
    "properties": {
        "resource_id": {"type": "string"}, "version": {"type": "integer"},
        "amount": {"type": "integer"},
    },
}
EXTERNAL_TEST_INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scenario", "value"],
    "properties": {
        "scenario": {"type": "string", "maxLength": 64, "enum": [
            "success", "timeout_before_send", "timeout_after_side_effect", "lost_response",
            "http_500", "http_400", "rate_limit", "remote_absent",
            "reconciliation_failure", "still_unknown", "crash_before_send",
            "crash_after_remote_success", "duplicate", "secret_error",
        ]},
        "value": {"type": "string", "maxLength": 200},
    },
}
EXTERNAL_TEST_OUTPUT = {
    "type": "object",
    "required": ["queue_status"],
    "properties": {"queue_status": {"type": "string"}},
}


ORDER_WRITES = frozenset({'orders.internal_note.add', 'orders.status.transition'})
WAREHOUSE_WRITES = frozenset({
    'inventory.count.pause', 'inventory.count.resume', 'inventory.count.keep_result',
    'inventory.count.session.start', 'inventory.count.record', 'inventory.count.complete', 'inventory.adjust',
    'orders.packing.shortage.report', 'orders.packing.confirm',
})
LOCAL_WRITES = ORDER_WRITES | WAREHOUSE_WRITES | invoice_payment_operations.WRITES
SERVICE_WRITES = invoice_amendment.WRITES | fulfillment_operations.WRITES | payment_reminders.WRITES
SUPERVISED_WRITES = LOCAL_WRITES | SERVICE_WRITES
_ORDER_WRITE_INPUT = {
    'type': 'object', 'additionalProperties': False,
    'required': ['order_id', 'expected_version', 'idempotency_key'],
    'properties': {
        'order_id': {'type': 'integer', 'minimum': 1},
        'expected_version': {'type': 'integer', 'minimum': 0},
        'idempotency_key': {'type': 'string', 'minLength': 1, 'maxLength': 200},
    },
}
_ORDER_WRITE_OUTPUT = {'type': 'object', 'required': ['ok', 'order_id', 'version'],
    'properties': {'ok': {'type': 'boolean'}, 'order_id': {'type': 'integer'},
                   'version': {'type': 'integer'}, 'status': {'type': 'string'}, 'note_id': {'type': 'integer'}}}

DASHBOARD_READ_INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {"include_items": {"type": "boolean"}},
}
DASHBOARD_READ_OUTPUT = {
    "type": "object", "required": [
        "ok", "read_model", "as_of", "complete", "truncated", "scope",
        "inventory_value", "new_orders", "issued_today", "ready_to_issue_today",
        "overdue_count", "overdue_amount", "replenishment_count", "replenishment_items",
    ],
    "properties": {
        "ok": {"type": "boolean"}, "read_model": {"type": "string"},
        "as_of": {"type": "string"}, "complete": {"type": "boolean"},
        "truncated": {"type": "boolean"}, "scope": {"type": "object"},
        "inventory_value": {"type": "number"}, "new_orders": {"type": "integer"},
        "issued_today": {"type": "integer"}, "ready_to_issue_today": {"type": "integer"},
        "overdue_count": {"type": "integer"}, "overdue_amount": {"type": "number"},
        "overdue_currency": {"type": "string"}, "overdue_by_currency": {"type": "object"},
        "replenishment_count": {"type": "integer"}, "replenishment_items": {"type": "array"},
    },
}

OPERATION_REGISTRY: dict[str, BusinessOperationDefinition] = {
    "agent.terminology.search": BusinessOperationDefinition(
        "agent.terminology.search", 1, "Odczytuje zapisane znaczenie terminu firmy i wersję. Query jest fragmentem nazwy terminu, nie zdaniem do interpretacji.",
        "inventory.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,"required":["query"],"properties":{"query":{"type":"string","minLength":1,"maxLength":80}}},
        {"type":"object","required":["ok","results"],"properties":{"ok":{"type":"boolean"},"results":{"type":"array"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "agent.terminology.remember": BusinessOperationDefinition(
        "agent.terminology.remember", 1, "Zapisuje wyłącznie potwierdzoną przez użytkownika terminologię firmy. Nie zapisuj przypuszczeń; przy niepewności najpierw dopytaj. expected_version=0 tworzy termin; zmiana wymaga aktualnej wersji z agent.terminology.search.",
        "agent.terminology.remember", approvals.GREEN, "NONE", frozenset({"AI_AGENT"}),
        {"type":"object","additionalProperties":False,"required":["term","meaning","confirmed_by_user","expected_version","source_run_id"],
         "properties":{"term":{"type":"string","minLength":1,"maxLength":80},
                       "meaning":{"type":"string","minLength":1,"maxLength":500},
                       "confirmed_by_user":{"type":"boolean"},
                       "expected_version":{"type":"integer","minimum":0,"maximum":2147483647},
                       "source_run_id":{"type":"string","format":"uuid","maxLength":36}}},
        {"type":"object","required":["ok","term","version"],"properties":{"ok":{"type":"boolean"},"term":{"type":"string"},"version":{"type":"integer"}}},
        IDEMPOTENCY_REQUIRED, "WRITE", False,
    ),
    "agent.memory.search": BusinessOperationDefinition(
        "agent.memory.search", 1, "Wyszukuje relewantne, potwierdzone preferencje pracy i procedury firmy.",
        "inventory.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,"required":["query"],"properties":{
            "query":{"type":"string","minLength":1,"maxLength":300},
            "category":{"type":"string","enum":["work_preferences","procedures"]}}},
        {"type":"object","required":["ok","results"],"properties":{"ok":{"type":"boolean"},"results":{"type":"array"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "agent.memory.remember": BusinessOperationDefinition(
        "agent.memory.remember", 1, "Zapisuje wyłącznie jawnie potwierdzoną preferencję pracy lub procedurę. relevance_terms określają pytania, przy których wpis jest pobierany.",
        "agent.terminology.remember", approvals.GREEN, "NONE", frozenset({"AI_AGENT"}),
        {"type":"object","additionalProperties":False,
         "required":["memory_key","category","scope","content","relevance_terms","confirmed_by_user","expected_version","source_run_id"],
         "properties":{"memory_key":{"type":"string","minLength":1,"maxLength":100},
                       "category":{"type":"string","enum":["work_preferences","procedures"]},
                       "scope":{"type":"string","enum":["company","user"]},
                       "content":{"type":"string","minLength":1,"maxLength":1000},
                       "relevance_terms":{"type":"array","minItems":1,"maxItems":12,"items":{"type":"string","minLength":2,"maxLength":60}},
                       "confirmed_by_user":{"type":"boolean"},
                       "expected_version":{"type":"integer","minimum":0,"maximum":2147483647},
                       "source_run_id":{"type":"string","format":"uuid","maxLength":36}}},
        {"type":"object","required":["ok","memory_key","version"],"properties":{"ok":{"type":"boolean"},"memory_key":{"type":"string"},"version":{"type":"integer"}}},
        IDEMPOTENCY_REQUIRED, "WRITE", False,
    ),
    "business.describe_schema": BusinessOperationDefinition(
        "business.describe_schema", 1,
        "Opisuje canonical business schema dostępny dla bieżącego aktora. Nie ujawnia tabel fizycznych ani SQL.",
        "business.generic_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_query.DESCRIBE_INPUT_SCHEMA,
        {"type":"object", "required":["ok","schema_version","entities"], "properties":{
            "ok":{"type":"boolean"}, "schema_version":{"type":"string"},
            "entities":{"type":"array", "maxItems":6}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.query": BusinessOperationDefinition(
        "business.query", 1,
        "Wykonuje jeden kontrolowany read-only canonical query. Przyjmuje wyłącznie strukturalny JSON DSL; queries pozwala pobrać kilka powiązanych zestawów danych w jednym wywołaniu.",
        "business.generic_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_query.QUERY_INPUT_SCHEMA,
        {"type":"object", "required":["ok","schema_version","results","result_cells"], "properties":{
            "ok":{"type":"boolean"}, "schema_version":{"type":"string"},
            "results":{"type":"array", "maxItems":6}, "result_cells":{"type":"integer"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.orders.state": BusinessOperationDefinition(
        "business.orders.state", 1,
        "Zwraca kompaktowy gotowy stan aktywnych zamówień i globalne pokrycie popytu per SKU. missing_qty_against_stock to brak wobec stanu fizycznego; covered_qty to część tego braku pokryta aktywnym confirmed incoming; uncovered_qty pozostaje do pokrycia. Planned P/O jest ignorowane. Nie przydzielaj tej samej dostawy osobno do zamówień.",
        "orders.fulfillment_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_read_models.ORDERS_STATE_INPUT, business_read_models.STATE_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.daily.state": BusinessOperationDefinition(
        "business.daily.state", 1,
        "Zwraca kompaktową listę działań wymaganych dziś: wysyłki, płatności, niepokryte braki i dostawy wymagające uwagi.",
        "business.generic_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_read_models.DAILY_STATE_INPUT, business_read_models.STATE_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "dashboard.read": BusinessOperationDefinition(
        "dashboard.read", 1,
        "Zwraca dokładne wartości kafelków głównego pulpitu: wartość magazynu, nowe i wydane dziś zamówienia, gotowe do wydania, zaległości oraz ranking uzupełnień. Korzysta z tej samej kalkulacji co dashboard.",
        "inventory.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        DASHBOARD_READ_INPUT, DASHBOARD_READ_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
        additional_required_permissions=("orders.read_full", "payments.read", "purchases.read", "inventory.replenishment_read"),
    ),
    "business.inventory.state": BusinessOperationDefinition(
        "business.inventory.state", 1,
        "Zwraca jedną kompaktową listę produktów z gotowym pokryciem popytu. covered_qty to brak pokryty aktywnym confirmed incoming, uncovered_qty to brak nadal niepokryty, a suggested_qty jest osobną rekomendacją zakupową i NIE oznacza braku zamówień. Planned P/O nie zwiększa pokrycia.",
        "inventory.replenishment_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_read_models.INVENTORY_STATE_INPUT, business_read_models.STATE_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.finance.state": BusinessOperationDefinition(
        "business.finance.state", 1,
        "Zwraca kompaktowy stan zaległych i bieżących należności oraz podstawowe podsumowanie sprzedaży.",
        "invoices.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_read_models.FINANCE_STATE_INPUT, business_read_models.STATE_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.deliveries.state": BusinessOperationDefinition(
        "business.deliveries.state", 1,
        "Zwraca jedną kompaktową listę aktywnych dostaw z Chin wraz z pozycjami, etapem i flagą requires_attention. Planned jest widoczne, ale nie stanowi pokrycia popytu.",
        "purchases.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        business_read_models.DELIVERIES_STATE_INPUT, business_read_models.STATE_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "inventory.product.search": BusinessOperationDefinition(
        "inventory.product.search", 1, "Wyszukuje wyłącznie produkty po SKU, modelu, wariancie lub nazwie produktu i zwraca ograniczony stan.",
        "inventory.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "SYSTEM", "AI_AGENT"}),
        PRODUCT_SEARCH_INPUT, PRODUCT_SEARCH_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "inventory.product.get": BusinessOperationDefinition(
        "inventory.product.get", 1, "Pobiera minimalny wewnętrzny widok produktu i stanu.",
        "inventory.read", approvals.GREEN, "NONE",
        frozenset({"HUMAN", "SYSTEM", "AI_AGENT"}),
        PRODUCT_GET_INPUT, PRODUCT_GET_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "inventory.summary": BusinessOperationDefinition(
        "inventory.summary", 1, "Podsumowuje cały magazyn: fizyczny stan, dostępność, rezerwacje i dostawy w drodze.",
        "inventory.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "SYSTEM", "AI_AGENT"}),
        INVENTORY_SUMMARY_INPUT, INVENTORY_SUMMARY_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "inventory.replenishment.ranking": BusinessOperationDefinition(
        "inventory.replenishment.ranking", 1,
        "Zwraca istniejący ranking uzupełniania używany przez UI. Domyślnie 5 pozycji; include_all=true zwraca do limitu bez własnych obliczeń AI.",
        "inventory.replenishment_read", approvals.GREEN, "NONE", frozenset({"HUMAN", "SYSTEM", "AI_AGENT"}),
        REPLENISHMENT_INPUT, REPLENISHMENT_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "orders.search": BusinessOperationDefinition(
        "orders.search", 1, "Wyszukuje zamówienia po numerze lub nazwie klienta (query), customer_id, product_id, statusie i okresie. date_field wybiera datę created_at (złożenie), shipped_at (wysyłka), packed_at (pakowanie); limit=1 zwraca najnowsze według wybranej daty. Nie utożsamiaj daty złożenia z wysłaniem.",
        "orders.read_full", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        ORDER_SEARCH_INPUT, _RESULTS_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "orders.get": BusinessOperationDefinition(
        "orders.get", 1, "Pobiera zamówienie z pozycjami po id/number albo najnowsze przez latest=true, opcjonalnie dla customer_id.",
        "orders.read_full", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        ORDER_GET_INPUT, _DETAIL_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "orders.summary": BusinessOperationDefinition(
        "orders.summary", 1,
        "Podsumowuje zamówienia w zadanym okresie i opcjonalnie dla konkretnego klienta. Używaj do pytań o łączną wartość, liczbę zamówień, liczbę sztuk lub podsumowanie statusów. Nie używaj do wyświetlania pojedynczego zamówienia.",
        "orders.read_full", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        ORDER_SUMMARY_INPUT, ORDER_SUMMARY_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "orders.fulfillment.readiness": BusinessOperationDefinition(
        "orders.fulfillment.readiness", 1,
        "Deterministically checks whether order items can be fully fulfilled from currently available inventory and reports shortages.",
        "orders.read_full", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        FULFILLMENT_READINESS_INPUT, FULFILLMENT_READINESS_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "orders.customer_shipping_options": BusinessOperationDefinition(
        "orders.customer_shipping_options", 1,
        "Odczytuje pozostałe pozycje aktywnych zamówień wskazanego klienta oraz fizyczny stan dokładnych SKU. potential_now_qty to wstępny pułap pakowania w obrębie tego klienta, a nie rezerwacja ani potwierdzenie nadania. Przy wielu pasujących klientach zwraca matches bez zgadywania.",
        "orders.read_full", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CUSTOMER_SHIPPING_OPTIONS_INPUT, CUSTOMER_SHIPPING_OPTIONS_OUTPUT,
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
        additional_required_permissions=("inventory.read",),
    ),
    packing_history.OPERATION: BusinessOperationDefinition(
        packing_history.OPERATION, 1,
        "Odczytuje pełny zakres listy pakowej ze wszystkich źródłowych zamówień. mode=current: aktualna wersja; mode=historical: wskazany snapshot (packing_list_key: poprzednia wersja); mode=shipment: finalna wersja potwierdzonej wysyłki, a przed wysyłką jawnie oznaczona bieżąca LP. Nigdy nie zastępuje LP pozycjami pojedynczego zamówienia.",
        "packing.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        PACKING_HISTORY_INPUT, PACKING_HISTORY_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    shipment_read.OPERATION: BusinessOperationDefinition(
        shipment_read.OPERATION, 1,
        'Odczytuje faktyczne wysyłki według shipped_at lub potwierdzonego zdarzenia, a ich zawartość z pełnych powiązanych faktur. mode=latest: ostatnia wysyłka; date: wszystkie wysyłki danego dnia; customer: ostatnia dla klienta. Finalna LP jest kontrolą zgodności. Rozbieżności i niejednoznaczne faktury są jawne. Nie odtwarza wysyłki z order_items.',
        'orders.read_full', approvals.GREEN, 'NONE', frozenset({'HUMAN','AI_AGENT'}),
        shipment_read.INPUT, shipment_read.OUTPUT, IDEMPOTENCY_NONE, 'READ_STANDARD', True,
        additional_required_permissions=('invoices.read',),
    ),
    "invoices.search": BusinessOperationDefinition(
        "invoices.search", 1, "Wyszukuje faktury, opcjonalnie dla customer_id; payment_status=unpaid oznacza nieopłacone, a zaległe obsługuje invoices.overdue.",
        "invoices.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        INVOICE_SEARCH_INPUT, _RESULTS_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "invoices.get": BusinessOperationDefinition(
        "invoices.get", 1, "Pobiera jedną fakturę po dokładnym id lub number; latest=true zwraca globalnie ostatnio wystawioną wraz z pozycjami.",
        "invoices.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        INVOICE_GET_INPUT, _DETAIL_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "invoices.overdue": BusinessOperationDefinition(
        "invoices.overdue", 1, "Zwraca zaległe faktury po terminie według Cash Flow, opcjonalnie ograniczone przez customer_id.",
        "payments.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        INVOICE_OVERDUE_INPUT, INVOICE_OVERDUE_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    payment_reminders.READ: BusinessOperationDefinition(
        payment_reminders.READ, 1,
        "Odczytuje faktury i historię prób przypomnień. Wynik rozróżnia brak rekordu, brak prób oraz niepełny limit.",
        "payments.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,"properties":{
            "invoice_id":{"type":"integer","minimum":1},
            "query":{"type":"string","minLength":1,"maxLength":160},
            "only_overdue":{"type":"boolean"},
            "limit":{"type":"integer","minimum":1,"maximum":100}}},
        {"type":"object","required":["ok","scope","complete","truncated","records","count"],
         "properties":{"ok":{"type":"boolean"},"scope":{"type":"object"},
                       "complete":{"type":"boolean"},"truncated":{"type":"boolean"},
                       "records":{"type":"array","maxItems":100},"count":{"type":"integer"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    payment_reminders.WRITE: BusinessOperationDefinition(
        payment_reminders.WRITE, 1,
        "Wysyła jedno przypomnienie o płatności przez istniejący mechanizm aplikacji. Wymaga zatwierdzenia i zmienia znacznik dopiero po potwierdzonym sukcesie.",
        "payments.remind", approvals.YELLOW, "REQUIRED", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,
         "required":["invoice_id","idempotency_key"],
         "properties":{"invoice_id":{"type":"integer","minimum":1},
                       "idempotency_key":{"type":"string","minLength":1,"maxLength":200}}},
        {"type":"object","required":["ok","invoice_id","reminder_sent","attempt_id"],
         "properties":{"ok":{"type":"boolean"},"invoice_id":{"type":"integer"},
                       "reminder_sent":{"type":"boolean"},"attempt_id":{"type":"string"},
                       "provider_confirmed":{"type":"boolean"}, "delivery_status":{"type":"string"},
                       "reconciliation_required":{"type":"boolean"}, "message":{"type":"string"}}},
        IDEMPOTENCY_REQUIRED, "WRITE", False,
    ),
    search_analytics.OPERATION: BusinessOperationDefinition(
        search_analytics.OPERATION, 1,
        "Zwraca pełne agregaty panelu wyszukiwań. models to rozpoznane modele; pustego models nie zastępuj rankingiem modeli z surowych fraz. phrase_ranking to osobno policzone frazy w całym okresie. Domyślnie bez szczegółowych intents; include_intents=true tylko do szczegółów. snapshot_id pozwala porównać odczyty.",
        "reports.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,"properties":{
            "days":{"type":"integer","enum":[7,30,90]},
            "query":{"type":"string","minLength":1,"maxLength":120},
            "customer_id":{"type":"string","minLength":1,"maxLength":160},
            "result":{"type":"string","enum":["all","yes","no"]},
            "include_intents":{"type":"boolean"},
            "limit":{"type":"integer","minimum":1,"maximum":200}}},
        {"type":"object","required":["ok","scope","complete","truncated","period","totals","models","missing","intents","aliases"],
         "properties":{"ok":{"type":"boolean"},"scope":{"type":"object"},
                       "complete":{"type":"boolean"},"truncated":{"type":"boolean"},
                       "period":{"type":"object"},"totals":{"type":"object"},
                       "models":{"type":"array"},"missing":{"type":"array"},
                       "snapshot_id":{"type":"string"},"rankings_complete":{"type":"boolean"},
                       "phrase_ranking":{"type":"array"},"phrase_count_basis":{"type":"string"},
                       "intents":{"type":"array","maxItems":200},"aliases":{"type":"object"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    CASHFLOW_READ_OPERATION: BusinessOperationDefinition(
        CASHFLOW_READ_OPERATION, 1,
        "Zwraca wartości z tego samego kalkulatora co panel Cash flow. section=sources udostępnia stronicowane składniki diagnostyczne; capabilities jawnie opisuje brak dziennej osi przyszłego salda.",
        "cashflow.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        {"type":"object","additionalProperties":False,"properties":{
            "section":{"type":"string","enum":["overview","inflows","sources","all"]},
            "source_type":{"type":"string","enum":["invoice","manual_expense","china_purchase_order_cost","cashflow_setting"]},
            "source_id":{"type":"string","minLength":1,"maxLength":120},
            "date_from":{"type":"string","format":"date"},
            "date_to":{"type":"string","format":"date"},
            "offset":{"type":"integer","minimum":0,"maximum":1000000},
            "limit":{"type":"integer","minimum":1,"maximum":500}}},
        {"type":"object","required":["ok","read_model","as_of","scope","complete","truncated","kpis","sales_chart","inflows","sources","sources_total","next_offset","capabilities"],
         "properties":{"ok":{"type":"boolean"},"read_model":{"type":"string"},
                       "as_of":{"type":"string"},"scope":{"type":"object"},
                       "complete":{"type":"boolean"},"truncated":{"type":"boolean"},
                       "kpis":{"type":"object"},"sales_chart":{"type":"array"},
                       "inflows":{"type":"array"},"sources":{"type":"array","maxItems":500},
                       "sources_total":{"type":"integer"},
                       "next_offset":{"type":["integer","null"]},
                       "capabilities":{"type":"object"}}},
        IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "customers.search": BusinessOperationDefinition(
        "customers.search", 1, "Wyszukuje firmy i klientów po pełnej lub skróconej nazwie, także bez spacji, oraz po NIP, e-mailu lub telefonie.",
        "customers.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CUSTOMER_SEARCH_INPUT, _RESULTS_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "customers.get": BusinessOperationDefinition(
        "customers.get", 1, "Pobiera dane klienta oraz zagregowaną historię zamówień i faktur.",
        "customers.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CUSTOMER_GET_INPUT, _DETAIL_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "china.orders.summary": BusinessOperationDefinition(
        "china.orders.summary", 1, "Liczy zamówienia zakupowe Chiny/P/O z tabel dostaw, domyślnie aktywne.",
        "purchases.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CHINA_SUMMARY_INPUT, CHINA_SUMMARY_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "china.orders.search": BusinessOperationDefinition(
        "china.orders.search", 1, "Searches and lists China purchase/shipping orders using structured filters.",
        "purchases.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CHINA_SEARCH_INPUT, CHINA_SEARCH_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "china.orders.get": BusinessOperationDefinition(
        "china.orders.get", 1, "Returns details and items for one China purchase/shipping order.",
        "purchases.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        CHINA_GET_INPUT, CHINA_GET_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "business.sales.summary": BusinessOperationDefinition(
        "business.sales.summary", 1, "Sprzedaż, liczba sprzedanych sztuk i ranking klientów według faktur z okresu issue_date (także nieopłaconych), z tego samego źródła co panel Cash Flow. Kwoty walut oddzielnie. Osobne order_* dotyczą daty zamówienia. customer_count i ranking_truncated określają pełność rankingu.",
        "reports.read", approvals.GREEN, "NONE", frozenset({"HUMAN", "AI_AGENT"}),
        SALES_SUMMARY_INPUT, SALES_SUMMARY_OUTPUT, IDEMPOTENCY_NONE, "READ_STANDARD", True,
    ),
    "internal.test.change_setting": BusinessOperationDefinition(
        "internal.test.change_setting", 1, "Zmienia wyłącznie izolowany zasób testowy.",
        "internal.test.change_setting", approvals.YELLOW, "REQUIRED",
        frozenset({"HUMAN", "AI_AGENT"}),
        PILOT_INPUT, PILOT_OUTPUT, IDEMPOTENCY_REQUIRED, "WRITE", False,
    ),
    "internal.test.external.execute": BusinessOperationDefinition(
        "internal.test.external.execute", 1, "Uruchamia wyłącznie izolowany adapter zewnętrzny bez sieci.",
        "internal.test.change_setting", approvals.YELLOW, "REQUIRED",
        frozenset({"HUMAN", "AI_AGENT"}),
        EXTERNAL_TEST_INPUT, EXTERNAL_TEST_OUTPUT, IDEMPOTENCY_REQUIRED, "WRITE", False,
    ),
}

_PID = {'type':'integer','minimum':1,'maximum':9_223_372_036_854_775_807}
_OID = dict(_PID)
_VERSION = {'type':'integer','minimum':0,'maximum':2_147_483_647}
_IDEM = {'type':'string','minLength':1,'maxLength':200}
_SESSION = {'type':'string','format':'uuid','maxLength':36}
_WAREHOUSE_OUTPUT = {'type':'object','additionalProperties':False,
    'required':['ok'], 'properties':{
        'ok':{'type':'boolean'}, 'product_id':{'type':'integer'}, 'order_id':{'type':'integer'},
        'count_id':{'type':'string'}, 'expected_quantity':{'type':'integer'},
        'counted_quantity':{'type':'integer'}, 'difference':{'type':'integer'},
        'document_stock':{'type':['integer','null']},
        'last_inventory_count':{'type':['integer','null']},
        'difference_document_vs_count':{'type':['integer','null']},
        'sku':{'type':'string'}, 'model':{'type':'string'}, 'name':{'type':'string'}, 'ean':{'type':'string'},
        'version':{'type':'integer'}, 'status':{'type':'string'}, 'ready':{'type':'boolean'},
        'order_number':{'type':'string'}, 'order_status':{'type':'string'},
        'total_items':{'type':'integer'}, 'total_units':{'type':'integer'},
        'missing_items':{'type':'array','maxItems':100}, 'shortage_id':{'type':'integer'},
        'matched_count':{'type':'integer'}, 'variance_count':{'type':'integer'},
        'adjusted_count':{'type':'integer'}, 'unresolved_count':{'type':'integer'},
        'positive_units':{'type':'integer'}, 'negative_units':{'type':'integer'},
        'items':{'type':'array','maxItems':500},
        'total_current_items':{'type':'integer'}, 'next_offset':{'type':['integer','null']},
        'next_cursor':{'type':['integer','null']}, 'timing':{'type':'object'},
    }}

def _warehouse_definition(name, description, permission, risk, properties, required, *, read_only=False):
    schema = {'type':'object','additionalProperties':False,'required':required,'properties':properties}
    return BusinessOperationDefinition(name, 1, description, permission, risk,
        'REQUIRED' if risk == approvals.YELLOW else 'NONE',
        frozenset({'HUMAN','AI_AGENT'}), schema, _WAREHOUSE_OUTPUT,
        IDEMPOTENCY_NONE if read_only else IDEMPOTENCY_REQUIRED,
        'READ_STANDARD' if read_only else 'WRITE', read_only)

OPERATION_REGISTRY.update({
    'inventory.count.session.start': _warehouse_definition(
        'inventory.count.session.start', 'Tworzy albo zwraca jedną aktywną sesję remanentu dla bieżącego pracownika i rozmowy.',
        'inventory.discrepancy_report', approvals.GREEN,
        {'conversation_id':_SESSION,'idempotency_key':_IDEM, 'count_session_id':_SESSION}, ['conversation_id','idempotency_key']),
    'inventory.count.get_expected': _warehouse_definition(
        'inventory.count.get_expected', 'Pobiera aktualny fizyczny stan produktu i wersję do bezpiecznego zapisu remanentu.',
        'inventory.read', approvals.GREEN, {'product_id':_PID}, ['product_id'], read_only=True),
    'inventory.count.summary': _warehouse_definition(
        'inventory.count.summary', 'Podsumowuje zapisaną sesję remanentu i nierozwiązane rozbieżności.',
        'inventory.read', approvals.GREEN, {'count_session_id':_SESSION,'conversation_id':_SESSION,
            'offset':{'type':'integer','minimum':0},'limit':{'type':'integer','minimum':1,'maximum':200}}, ['count_session_id'], read_only=True),
    'inventory.count.record': _warehouse_definition(
        'inventory.count.record', 'Zapisuje obserwację fizycznego liczenia bez zmiany stanu magazynowego. Gdy difference jest różne od zera, zapytaj użytkownika czy przygotować korektę i nie kończ bieżącej rozbieżności sugestią kolejnego produktu.',
        'inventory.discrepancy_report', approvals.GREEN,
        {'product_id':_PID,'count_session_id':_SESSION,'conversation_id':_SESSION,'counted_quantity':{'type':'integer','minimum':0},
         'expected_version':_VERSION,'idempotency_key':_IDEM,'note':{'type':'string','minLength':1,'maxLength':500}},
        ['product_id','count_session_id','counted_quantity','expected_version','idempotency_key']),
    'inventory.count.complete': _warehouse_definition(
        'inventory.count.complete', 'Kończy remanent po policzeniu dodatnich stanów i rozstrzygnięciu różnic. Pominięte produkty wymagają przeglądu na ekranie.',
        'inventory.discrepancy_report', approvals.GREEN,
        {'count_session_id':_SESSION,'conversation_id':_SESSION,'idempotency_key':_IDEM,
         'reviewed_omissions':{'type':'string','minLength':64,'maxLength':64}}, ['count_session_id','idempotency_key']),
    'inventory.adjust': _warehouse_definition(
        'inventory.adjust', 'Po jednoznacznej zgodzie użytkownika przygotowuje human approval; dopiero po zatwierdzeniu ustawia stan na zapisaną ilość policzoną. Różnicę wylicza backend.',
        'inventory.adjust', approvals.YELLOW,
        {'product_id':_PID,'count_session_id':_SESSION,'conversation_id':_SESSION,'expected_version':_VERSION,'idempotency_key':_IDEM},
        ['product_id','count_session_id','expected_version','idempotency_key']),
    'orders.packing.check': _warehouse_definition(
        'orders.packing.check', 'Sprawdza kompletność zamówienia wspólnym algorytmem dostępności magazynowej.',
        'packing.read', approvals.GREEN, {'order_id':_OID}, ['order_id'], read_only=True),
    'orders.packing.shortage.report': _warehouse_definition(
        'orders.packing.shortage.report', 'Zapisuje potwierdzony fizycznie brak podczas pakowania bez zmiany stanu i statusu.',
        'packing.prepare', approvals.GREEN,
        {'order_id':_OID,'product_id':_PID,'missing_quantity':{'type':'integer','minimum':1},
         'idempotency_key':_IDEM,'note':{'type':'string','minLength':1,'maxLength':500}},
        ['order_id','product_id','missing_quantity','idempotency_key']),
    'orders.packing.confirm': _warehouse_definition(
        'orders.packing.confirm', 'Po zatwierdzeniu oznacza kompletne zamówienie jako spakowane; nie zdejmuje ponownie stanu.',
        'packing.confirm', approvals.YELLOW,
        {'order_id':_OID,'expected_version':_VERSION,'idempotency_key':_IDEM,'human_confirmed':{'type':'boolean'}},
        ['order_id','expected_version','idempotency_key','human_confirmed']),
})

for _count_action in ('pause', 'resume', 'keep_result'):
    _count_props = {'count_session_id':_SESSION,'conversation_id':_SESSION,'idempotency_key':_IDEM}
    _count_required = ['count_session_id','idempotency_key']
    if _count_action == 'keep_result':
        _count_props.update(product_id=_PID, expected_version=_VERSION)
        _count_required += ['product_id', 'expected_version']
    OPERATION_REGISTRY['inventory.count.'+_count_action] = _warehouse_definition(
        'inventory.count.'+_count_action,
        {'pause':'Zapisuje przerwę w liczeniu bez zamykania rocznego dokumentu.',
         'resume':'Wznawia pomiar aktywnego czasu liczenia.',
         'keep_result':'Po jawnej decyzji zachowuje policzoną ilość bez zmiany stock i wycofuje oczekiwanie korekty.'}[_count_action],
        'inventory.discrepancy_report', approvals.GREEN, _count_props, _count_required)
OPERATION_REGISTRY['inventory.count.history'] = _warehouse_definition(
    'inventory.count.history', 'Stronicowana historia wszystkich obserwacji i ponownych liczeń.',
    'inventory.read', approvals.GREEN, {'count_session_id':_SESSION,'conversation_id':_SESSION,
        'after_item_id':{'type':'integer','minimum':0},'limit':{'type':'integer','minimum':1,'maximum':200}},
    ['count_session_id'], read_only=True)


for _name, _permission, _risk, _field, _rule in (
    ('orders.internal_note.add', 'orders.internal_note.add', approvals.GREEN, 'note',
     {'type': 'string', 'minLength': 1, 'maxLength': 2000}),
    ('orders.status.transition', 'orders.change_status', approvals.YELLOW, 'target_status',
     {'type': 'string', 'enum': sorted(order_write.STATUSES)}),
):
    _schema = json.loads(json.dumps(_ORDER_WRITE_INPUT))
    _schema['required'].append(_field)
    _schema['properties'][_field] = _rule
    OPERATION_REGISTRY[_name] = BusinessOperationDefinition(
        _name, 1,
        ('Adds a private internal order note. ' if _risk == approvals.GREEN else
         'Requests a human-approved order status change; never executes before approval. ') +
        'Use expected_version=0 initially; a CONFLICT reports the current version. Review conflicts before retrying with a fresh idempotency_key. Reuse the same key and arguments for network retries.',
        _permission, _risk, 'NONE' if _risk == approvals.GREEN else 'REQUIRED',
        frozenset({'HUMAN', 'AI_AGENT'}), _schema, _ORDER_WRITE_OUTPUT,
        IDEMPOTENCY_REQUIRED, 'WRITE', False,
    )
_order_status_handler = None

def configure_order_status(handler):
    global _order_status_handler
    _order_status_handler = handler


_connection_factory: Callable[[], sqlite3.Connection] | None = None
_configuration_lock = threading.Lock()


def configure(connection_factory: Callable[[], sqlite3.Connection]) -> None:
    if not callable(connection_factory):
        raise TypeError("connection_factory musi być wywoływalne")
    global _connection_factory
    with _configuration_lock:
        _connection_factory = connection_factory
    business_query.configure(connection_factory)


def _factory() -> Callable[[], sqlite3.Connection]:
    if _connection_factory is None:
        raise RuntimeError("Business Operations nie zostały skonfigurowane")
    return _connection_factory


def _operation_feature_disabled(operation_name: str) -> bool:
    if operation_name in GENERIC_READ_OPERATIONS:
        return not (business_query.enabled() or business_read_models.enabled())
    if operation_name in HIGH_LEVEL_READ_OPERATIONS:
        return not business_read_models.enabled()
    return False


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def initialize_schema(db: sqlite3.Connection) -> None:
    invoice_amendment.initialize(db)
    fulfillment_operations.initialize(db)
    payment_reminders.initialize(db)
    search_analytics.initialize(db)
    db.executescript((Path(__file__).parent / 'migrations' / 'first_supervised_write.sql').read_text(encoding='utf-8'))
    db.executescript((Path(__file__).parent / 'migrations' / 'warehouse_operations.sql').read_text(encoding='utf-8'))
    import inventory_recount
    inventory_recount.initialize(db)
    import inventory_count_lifecycle
    inventory_count_lifecycle.initialize(db)
    import human_approval
    human_approval.initialize(db)
    count_columns = {row['name'] for row in db.execute('PRAGMA table_info(internal_inventory_count_sessions)').fetchall()}
    if 'conversation_id' not in count_columns:
        db.execute("ALTER TABLE internal_inventory_count_sessions ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''")
    if 'active_product_id' not in count_columns:
        try:
            db.execute("ALTER TABLE internal_inventory_count_sessions ADD COLUMN active_product_id INTEGER")
        except sqlite3.OperationalError as exc:
            # Two workers can inspect the old schema before either commits.
            if 'duplicate column name' not in str(exc).lower():
                raise
    if 'voice_state' not in count_columns:
        try:
            db.execute("ALTER TABLE internal_inventory_count_sessions ADD COLUMN voice_state TEXT NOT NULL DEFAULT 'WAIT_PRODUCT'")
            db.execute("UPDATE internal_inventory_count_sessions SET voice_state='WAIT_COUNT' WHERE active_product_id IS NOT NULL AND status='OPEN'")
        except sqlite3.OperationalError as exc:
            if 'duplicate column name' not in str(exc).lower():
                raise
    if 'pending_approval_id' not in count_columns:
        try:
            db.execute("ALTER TABLE internal_inventory_count_sessions ADD COLUMN pending_approval_id TEXT")
        except sqlite3.OperationalError as exc:
            if 'duplicate column name' not in str(exc).lower():
                raise
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_inventory_count_open_owner_conversation
                  ON internal_inventory_count_sessions(created_by,conversation_id)
                  WHERE status='OPEN' AND conversation_id<>''""")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS internal_operation_executions(
            execution_id TEXT PRIMARY KEY,
            operation TEXT NOT NULL,
            operation_version INTEGER NOT NULL CHECK(operation_version > 0),
            actor_id TEXT NOT NULL REFERENCES internal_actors(actor_id) ON DELETE RESTRICT,
            actor_type TEXT NOT NULL CHECK(actor_type IN ('HUMAN','SYSTEM','AI_AGENT')),
            permission TEXT NOT NULL REFERENCES internal_permissions(permission_key) ON DELETE RESTRICT,
            risk_level TEXT NOT NULL CHECK(risk_level IN ('GREEN','YELLOW','RED')),
            approval_id TEXT REFERENCES internal_approval_requests(approval_id) ON DELETE RESTRICT,
            entity_type TEXT,
            entity_id TEXT,
            idempotency_key TEXT,
            input_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('CREATED','PENDING_APPROVAL','AUTHORIZED','RUNNING','SUCCESS','FAILED','CONFLICT','DENIED')),
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            request_id TEXT NOT NULL,
            correlation_id TEXT NOT NULL,
            error_code TEXT,
            safe_error_message TEXT,
            result_summary TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_internal_operation_idempotency
            ON internal_operation_executions(operation,operation_version,actor_id,idempotency_key)
            WHERE idempotency_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_internal_operation_execution_status
            ON internal_operation_executions(status,created_at);
        CREATE INDEX IF NOT EXISTS idx_internal_operation_execution_correlation
            ON internal_operation_executions(correlation_id);
        CREATE INDEX IF NOT EXISTS idx_internal_operation_execution_approval
            ON internal_operation_executions(approval_id);
        """
    )
    db.commit()


def _trusted_actor(actor: ActorContext | None) -> ActorContext:
    if actor is None or not isinstance(actor, ActorContext):
        raise ControlledOperationError("UNTRUSTED_ACTOR", "Brak zaufanego ActorContext", status=DENIED)
    trusted = load_actor_context(
        actor.actor_id, request_id=actor.request_id, session_id=actor.session_id,
        credential_id=actor.credential_id, delegated_by_actor_id=actor.delegated_by_actor_id,
        reason=actor.reason, source=actor.source,
    )
    if trusted is None or trusted.actor_type != actor.actor_type:
        raise ControlledOperationError("UNTRUSTED_ACTOR", "Tożsamość aktora jest niezaufana", status=DENIED)
    return trusted


def _validate_value(name: str, value: Any, rule: Mapping[str, Any]) -> Any:
    expected = rule.get("type")
    if expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ControlledOperationError("INVALID_INPUT", f"Pole {name} musi być liczbą całkowitą", status=DENIED)
        if value < rule.get("minimum", value) or value > rule.get("maximum", value):
            raise ControlledOperationError("INVALID_INPUT", f"Pole {name} przekracza dozwolony zakres", status=DENIED)
    elif expected == "string":
        if not isinstance(value, str) or len(value) < rule.get("minLength", 1) or len(value) > rule.get("maxLength", 2_000):
            raise ControlledOperationError("INVALID_INPUT", f"Pole {name} ma nieprawidłową wartość", status=DENIED)
        if rule.get("format") == "uuid":
            try:
                value = str(uuid.UUID(value))
            except (ValueError, AttributeError, TypeError):
                raise ControlledOperationError("INVALID_INPUT", f"Pole {name} musi być UUID", status=DENIED)
    elif expected == "boolean":
        if not isinstance(value, bool):
            raise ControlledOperationError("INVALID_INPUT", f"Pole {name} musi być wartością logiczną", status=DENIED)
    if "enum" in rule and value not in rule["enum"]:
        raise ControlledOperationError("INVALID_INPUT", f"Pole {name} ma wartość spoza enum", status=DENIED)
    return value


def validate_input(definition: BusinessOperationDefinition, supplied: Any) -> dict[str, Any]:
    if not isinstance(supplied, Mapping):
        raise ControlledOperationError("INVALID_INPUT", "Input musi być obiektem", status=DENIED)
    properties = definition.input_schema["properties"]
    unknown = set(supplied) - set(properties)
    if unknown:
        raise ControlledOperationError("UNKNOWN_INPUT_FIELD", "Input zawiera niedozwolone pola", status=DENIED)
    missing = set(definition.input_schema.get("required", ())) - set(supplied)
    if missing:
        raise ControlledOperationError("MISSING_INPUT_FIELD", "Brakuje wymaganego pola", status=DENIED)
    return {name: _validate_value(name, supplied[name], properties[name]) for name in supplied}


def validate_output(definition: BusinessOperationDefinition, supplied: Any) -> dict[str, Any]:
    if not isinstance(supplied, Mapping):
        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", "Handler zwrócił nieprawidłowy wynik")
    schema = definition.output_schema
    if set(schema.get("required", ())) - set(supplied):
        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", "Handler nie zwrócił wymaganych pól")
    if set(supplied) - set(schema.get("properties", {})):
        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", "Handler zwrócił niedozwolone pola")
    for name, value in supplied.items():
        expected = schema["properties"][name].get("type")
        allowed = set(expected if isinstance(expected, list) else [expected])
        actual = "null" if value is None else "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "number" if isinstance(value, float) else "string" if isinstance(value, str) else "array" if isinstance(value, list) else "object" if isinstance(value, Mapping) else "other"
        if actual not in allowed:
            raise ControlledOperationError("INVALID_HANDLER_OUTPUT", f"Handler zwrócił zły typ pola {name}")
        if actual == "array":
            if len(value) > schema["properties"][name].get("maxItems", 100):
                raise ControlledOperationError("INVALID_HANDLER_OUTPUT", f"Handler zwrócił za dużo elementów pola {name}")
            item_schema = schema["properties"][name].get("items", {})
            for item in value:
                if item_schema.get("properties"):
                    if not isinstance(item, Mapping):
                        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", f"Handler zwrócił zły element pola {name}")
                    if set(item_schema.get("required", ())) - set(item) or set(item) - set(item_schema["properties"]):
                        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", f"Handler zwrócił nieprawidłowe pola {name}")
                elif item_schema.get("type"):
                    item_actual = (
                        "null" if item is None else "boolean" if isinstance(item, bool)
                        else "integer" if isinstance(item, int) else "number" if isinstance(item, float)
                        else "string" if isinstance(item, str) else "array" if isinstance(item, list)
                        else "object" if isinstance(item, Mapping) else "other"
                    )
                    item_expected = item_schema["type"]
                    item_allowed = set(item_expected if isinstance(item_expected, list) else [item_expected])
                    if item_actual not in item_allowed:
                        raise ControlledOperationError("INVALID_HANDLER_OUTPUT", f"Handler zwrócił zły element pola {name}")
    return dict(supplied)


def _fingerprint(definition: BusinessOperationDefinition, actor: ActorContext, data: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"operation": definition.operation_name, "version": definition.operation_version,
         "actor_id": actor.actor_id,
         "input": ({'payload': dict(data), 'initiated_by': actor.delegated_by_actor_id}
                   if definition.operation_name in SUPERVISED_WRITES else sanitize_audit_data(dict(data)))},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entity(definition: BusinessOperationDefinition, data: Mapping[str, Any]) -> tuple[str, str, int | None]:
    if definition.operation_name in invoice_payment_operations.WRITES:
        return 'invoice',str(data['invoice_id']),data['expected_version']
    if definition.operation_name == "business.describe_schema":
        return "business_schema", "canonical-v1", None
    if definition.operation_name == "business.query":
        return "business_query", "canonical-v1", None
    if definition.operation_name == "business.orders.state":
        return "orders_operational_state", str(data.get("order_id") or data.get("customer_id") or "active"), None
    if definition.operation_name == "business.daily.state":
        return "daily_operational_state", "today", None
    if definition.operation_name == "dashboard.read":
        return "dashboard", "main", None
    if definition.operation_name == "business.inventory.state":
        return "inventory_operational_state", "current", None
    if definition.operation_name == "business.finance.state":
        return "finance_operational_state", str(data.get("period") or "this_month"), None
    if definition.operation_name == "business.deliveries.state":
        return "deliveries_operational_state", "active", None
    if definition.operation_name == packing_history.OPERATION:
        selector = (data.get("batch_id") or data.get("order_id") or data.get("customer_id")
                    or data.get("customer") or "latest")
        return "packing_history", str(selector), None
    if definition.operation_name == shipment_read.OPERATION:
        return 'shipment', str(data.get('date') or data.get('customer_id') or data.get('customer') or 'latest'), None
    if definition.operation_name in {payment_reminders.READ, payment_reminders.WRITE}:
        return "invoice", str(data.get("invoice_id") or data.get("query") or "overdue"), None
    if definition.operation_name == search_analytics.OPERATION:
        return "search_analytics", str(data.get("days") or 30), None
    if definition.operation_name == CASHFLOW_READ_OPERATION:
        return "cashflow", str(data.get("section") or "overview"), None
    if definition.operation_name == 'approval.decide':
        return 'approval', data['approval_id'], None
    if definition.operation_name == 'shipping.capabilities':
        return 'capability', 'shipping', None
    if definition.operation_name in fulfillment_operations.READS | fulfillment_operations.WRITES:
        return 'order', str(data['order_id']), data.get('expected_version')
    if definition.operation_name in {invoice_amendment.READ, invoice_amendment.WRITE}:
        return 'invoice', str(data['invoice_id']), data.get('expected_version')
    if definition.operation_name in ORDER_WRITES:
        return 'order', str(data['order_id']), data['expected_version']
    if definition.operation_name in {'inventory.count.get_expected','inventory.count.record','inventory.count.keep_result','inventory.adjust'}:
        return 'product', str(data['product_id']), data.get('expected_version')
    if definition.operation_name in {'inventory.count.summary','inventory.count.complete','inventory.count.history','inventory.count.pause','inventory.count.resume'}:
        return 'inventory_count_session', str(data['count_session_id']), None
    if definition.operation_name == 'inventory.count.session.start':
        return 'inventory_count_session', str(data['conversation_id']), None
    if definition.operation_name in {'orders.packing.check','orders.packing.shortage.report','orders.packing.confirm'}:
        return 'order', str(data['order_id']), data.get('expected_version')
    if definition.operation_name == "agent.terminology.search":
        return "agent_terminology_search", data["query"], None
    if definition.operation_name == "agent.terminology.remember":
        return "agent_terminology", data["term"], data["expected_version"]
    if definition.operation_name == "agent.memory.search":
        return "agent_memory_search", sanitize_audit_text(data["query"])[:120], None
    if definition.operation_name == "agent.memory.remember":
        return "agent_memory", data["memory_key"], data["expected_version"]
    if definition.operation_name == "inventory.product.search":
        return "product_search", sanitize_audit_text(data["query"])[:120], None
    if definition.operation_name == "inventory.product.get":
        return "product", str(data["product_id"]), None
    if definition.operation_name == "inventory.summary":
        return "inventory_summary", "all", None
    if definition.operation_name == "inventory.replenishment.ranking":
        return "inventory_replenishment", "all", None
    if definition.operation_name in {"orders.search", "invoices.search", "invoices.overdue", "customers.search"}:
        return definition.operation_name.replace(".", "_"), sanitize_audit_text(data.get("query", "all"))[:160], None
    if definition.operation_name == "orders.summary":
        return "orders_summary", str(data.get("customer_id") or data.get("period") or "all"), None
    if definition.operation_name == "orders.fulfillment.readiness":
        return "order_fulfillment_readiness", str(data.get("order_id") or "all"), None
    if definition.operation_name == "orders.customer_shipping_options":
        return "customer_shipping_options", sanitize_audit_text(data["customer"])[:160], None
    if definition.operation_name in {"orders.get", "invoices.get"}:
        return definition.operation_name.split(".")[0][:-1], str(data.get("id") or data.get("number") or ("latest" if data.get("latest") else "")), None
    if definition.operation_name == "customers.get":
        return "customer", str(data["customer_id"]), None
    if definition.operation_name == "china.orders.summary":
        return "china_orders_summary", str(data.get("scope") or "active"), None
    if definition.operation_name == "china.orders.search":
        return "china_order_search", str(data.get("status") or data.get("supplier") or "all"), None
    if definition.operation_name == "china.orders.get":
        return "china_order", str(data.get("id") or data.get("number") or ""), None
    if definition.operation_name == "business.sales.summary":
        return "sales_summary", str(data.get("period") or "this_month"), None
    if definition.operation_name == "internal.test.change_setting":
        return "internal_versioned_resource", data["resource_id"], data["expected_version"]
    if definition.operation_name == "internal.test.external.execute":
        return "external_test_operation", str(data["value"]), None
    raise ControlledOperationError("REGISTRY_INCONSISTENT", "Brak mapowania obiektu", status=DENIED)


def _result_from_row(row, *, status: str | None = None) -> OperationResult:
    data = json.loads(row["result_summary"]) if row["result_summary"] else None
    return OperationResult(
        status=status or row["status"], data=data, operation=row["operation"],
        operation_version=int(row["operation_version"]), execution_id=row["execution_id"],
        request_id=row["request_id"], correlation_id=row["correlation_id"],
        approval_id=row["approval_id"] or "", error_code=row["error_code"] or "",
        safe_error_message=row["safe_error_message"] or "",
    )


def _execution(execution_id: str):
    db = _factory()()
    try:
        return db.execute("SELECT * FROM internal_operation_executions WHERE execution_id=?", (execution_id,)).fetchone()
    finally:
        db.close()


def _wait_for_idempotent_result(execution_id: str):
    """Return the stored terminal result when an identical local write is in flight."""
    deadline = time.monotonic() + IDEMPOTENT_REPLAY_WAIT_SECONDS
    row = _execution(execution_id)
    while row is not None and row["status"] == "RUNNING" and time.monotonic() < deadline:
        time.sleep(0.01)
        row = _execution(execution_id)
    return row


def _idempotent_execution(definition, actor, key):
    if not key:
        return None
    db = _factory()()
    try:
        return db.execute(
            """SELECT * FROM internal_operation_executions
               WHERE operation=? AND operation_version=? AND actor_id=? AND idempotency_key=?""",
            (definition.operation_name, definition.operation_version, actor.actor_id, key),
        ).fetchone()
    finally:
        db.close()


def _audit(event: str, definition, actor, row, result: str, *, error_code="", message="", transaction_connection=None):
    record_audit_event(
        event, result=result, actor_context=actor,
        permission=definition.required_permission,
        entity_type=row["entity_type"] or "business_operation",
        entity_id=row["entity_id"] or row["execution_id"],
        correlation_id=row["correlation_id"], approval_required=bool(row["approval_id"]),
        approval_id=row["approval_id"] or "", risk_level=definition.risk_level,
        error_code=error_code, error_message=message,
        idempotency_key=row["idempotency_key"] or "",
        after_state={"execution_id": row["execution_id"], "execution_status": row["status"],
                     "target_operation": definition.operation_name,
                     "target_operation_version": definition.operation_version},
        source="business_operations", transaction_connection=transaction_connection,
    )


def _create_execution(definition, actor, fingerprint, entity_type, entity_id, expected_version, key, correlation):
    execution_id = str(uuid.uuid4())
    now = _now()
    db = _factory()()
    try:
        db.execute(
            """INSERT INTO internal_operation_executions(
                execution_id,operation,operation_version,actor_id,actor_type,permission,
                risk_level,entity_type,entity_id,idempotency_key,input_fingerprint,status,
                created_at,request_id,correlation_id,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,'CREATED',?,?,?,?)""",
            (execution_id, definition.operation_name, definition.operation_version,
             actor.actor_id, actor.actor_type, definition.required_permission,
             definition.risk_level, entity_type, entity_id, key or None, fingerprint,
             now, actor.request_id or str(uuid.uuid4()), correlation, now),
        )
        row = db.execute("SELECT * FROM internal_operation_executions WHERE execution_id=?", (execution_id,)).fetchone()
        if not definition.read_only:
            _audit("business_operation.requested", definition, actor, row, SUCCESS, transaction_connection=db)
        db.commit()
        return row
    except sqlite3.IntegrityError:
        db.rollback()
        existing = _idempotent_execution(definition, actor, key)
        if existing is not None:
            return existing
        raise
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _persist_gate_denial(definition, actor, input_data, correlation, error):
    fingerprint = _fingerprint(definition, actor, input_data if isinstance(input_data, Mapping) else {"invalid_input": True})
    row = _create_execution(definition, actor, fingerprint, "business_operation", definition.operation_name, None, "", correlation)
    changed = _transition(
        row["execution_id"], definition, actor, "DENIED", "business_operation.denied", DENIED,
        error_code=error.error_code, message=error.safe_message, completed=True,
        expected_statuses=("CREATED",),
    )
    return _result_from_row(changed)


def _transition(execution_id, definition, actor, status, event, result, *, approval_id=None, error_code="", message="", data=None, started=False, completed=False, expected_statuses=()):
    now = _now()
    db = _factory()()
    try:
        assignments = ["status=?", "updated_at=?"]
        values: list[Any] = [status, now]
        if approval_id is not None:
            assignments.append("approval_id=?"); values.append(approval_id or None)
        if started:
            assignments.append("started_at=COALESCE(started_at,?)"); values.append(now)
        if completed:
            assignments.append("completed_at=?"); values.append(now)
        if error_code:
            assignments.extend(["error_code=?", "safe_error_message=?"])
            values.extend([error_code[:128], sanitize_audit_text(message)])
        if data is not None:
            assignments.append("result_summary=?")
            values.append(json.dumps(sanitize_audit_data(data), ensure_ascii=False, separators=(",", ":")))
        sql = "UPDATE internal_operation_executions SET " + ",".join(assignments) + " WHERE execution_id=?"
        values.append(execution_id)
        if expected_statuses:
            sql += " AND status IN (" + ",".join("?" for _ in expected_statuses) + ")"
            values.extend(expected_statuses)
        cursor = db.execute(sql, values)
        if cursor.rowcount != 1:
            db.rollback(); return None
        row = db.execute("SELECT * FROM internal_operation_executions WHERE execution_id=?", (execution_id,)).fetchone()
        if event:
            _audit(event, definition, actor, row, result, error_code=error_code, message=message, transaction_connection=db)
        db.commit()
        return row
    except Exception:
        db.rollback(); raise
    finally:
        db.close()


def _product_get(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        row = db.execute(
            """SELECT p.id,p.sku,p.model,p.ean,p.name,COALESCE(s.qty,0) AS stock
               FROM products p LEFT JOIN stock s ON s.product_id=p.id
               WHERE p.id=? AND COALESCE(p.archived,0)=0""",
            (data["product_id"],),
        ).fetchone()
    finally:
        if transaction_connection is None:
            db.close()
    if row is None:
        raise ControlledOperationError("PRODUCT_NOT_FOUND", "Nie znaleziono produktu", status=NOOP)
    metric=next((item for item in build_replenishment_analysis(_factory(),today=_business_now().date())
                 if int(item['id'])==int(row['id'])),{})
    return {"ok": True, "id": row["id"], "sku": row["sku"], "model": row["model"],
            "ean": row["ean"], "name": row["name"], "stock": int(row["stock"]),
            "ordered_quantity":int(metric.get('reserved_qty') or 0),
            "incoming_quantity":int(metric.get('incoming_qty') or 0),
            "available_for_customers":int(metric.get('available_qty') or 0),
            "image_requested":data.get('include_image') is True}


def _product_match_rank(row, query, *, exact_only=False):
    """One token matcher for catalog search and counting (ZIP42 matching rules)."""
    query = _voice_product_key(query)
    fields = [_voice_product_key(row[field]) for field in ('sku', 'model', 'name', 'ean')]
    compact = query.replace(' ', '')
    compact_fields = [field.replace(' ', '') for field in fields]
    if not query:
        return None
    exact = query in fields or compact in compact_fields
    if exact_only and not exact:
        return None
    combined = ' '.join(fields)
    if not (exact or any(query in field for field in fields)
            or any(compact in field for field in compact_fields)
            or all(token in combined for token in query.split())):
        return None
    priority = (0 if query == fields[0] else 1 if exact else
                2 if compact_fields[0].startswith(compact) else
                3 if any(field.startswith(query) for field in fields[1:3]) else 4)
    return priority, fields[0], int(row['id'])


def _one_edit_apart(left, right):
    """Return True for one substitution, insertion or deletion in one catalog token."""
    if left == right or abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    if len(left) > len(right):
        left, right = right, left
    index = 0
    while index < len(left) and left[index] == right[index]:
        index += 1
    return left[index:] == right[index + 1:]


def _product_typo_rank(row, query):
    """Catalog-driven STT fallback: permit one single-character token error."""
    query_tokens = _voice_product_key(query).split()
    if not query_tokens:
        return None
    fields = [_voice_product_key(row[field]) for field in ('sku', 'model', 'name', 'ean')]
    best = None
    for field_index, field in enumerate(fields):
        field_tokens = field.split()
        if len(query_tokens) != len(field_tokens):
            continue
        errors = sum(a != b for a, b in zip(query_tokens, field_tokens))
        if errors != 1:
            continue
        if not all(a == b or _one_edit_apart(a, b) for a, b in zip(query_tokens, field_tokens)):
            continue
        candidate = (field_index, fields[0], int(row['id']))
        best = candidate if best is None or candidate < best else best
    return best


def _product_search(data, actor, correlation_id, transaction_connection=None):
    query = " ".join(str(data["query"]).strip().casefold().split())
    tokens = [token for token in re.split(r"[^\w]+", query, flags=re.UNICODE) if token][:8]
    if not tokens:
        raise ControlledOperationError("INVALID_INPUT", "Fraza wyszukiwania jest pusta", status=DENIED)
    db = transaction_connection or _factory()()
    try:
        catalog = db.execute(
            """SELECT p.id,p.sku,p.model,p.name,p.ean,COALESCE(s.qty,0) stock
               FROM products p LEFT JOIN stock s ON s.product_id=p.id
               WHERE COALESCE(p.archived,0)=0"""
        ).fetchall()
    finally:
        if transaction_connection is None:
            db.close()

    found = [(rank, row) for row in catalog
             if (rank := _product_match_rank(row, query)) is not None]
    found.sort(key=lambda item: item[0])
    selected = [row for _, row in found[:MAX_PRODUCT_SEARCH_RESULTS]]
    physical_only = data.get('physical_only') is True
    metrics = {} if physical_only else {
        int(item['id']): item
        for item in build_replenishment_analysis(_factory(), today=_business_now().date())
    }
    candidates = []
    for row in selected:
        candidate = {"id": int(row["id"]), "sku": row["sku"] or "", "model": row["model"],
                     "name": row["name"], "stock": int(row["stock"])}
        if not physical_only:
            candidate.update(
                ordered_quantity=int(metrics.get(int(row['id']), {}).get('reserved_qty') or 0),
                incoming_quantity=int(metrics.get(int(row['id']), {}).get('incoming_qty') or 0),
                available_for_customers=int(metrics.get(int(row['id']), {}).get('available_qty') or 0),
                image_requested=data.get('include_image') is True,
            )
        candidates.append(candidate)
    return {"ok": True, "query": query, "candidates": candidates,
            "count": len(candidates), "truncated": len(found) > MAX_PRODUCT_SEARCH_RESULTS}


def _business_now() -> datetime:
    return datetime.now(WARSAW_TZ)


def _iso_date(value: str, field: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ControlledOperationError("INVALID_DATE", f"Pole {field} musi mieć format RRRR-MM-DD", status=DENIED)


def _date_bounds(data: Mapping[str, Any], *, default_period="all") -> tuple[str | None, str | None]:
    period = data.get("period") or default_period
    today = _business_now().date()
    if period == "all":
        start = end = None
    elif period == "today":
        start = end = today
    elif period == "yesterday":
        start = end = today - timedelta(days=1)
    elif period == "this_week":
        start, end = today - timedelta(days=today.weekday()), today
    elif period == "this_month":
        start, end = today.replace(day=1), today
    elif period == "previous_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    elif period == "last_7_days":
        start, end = today - timedelta(days=6), today
    elif period == "last_30_days":
        start, end = today - timedelta(days=29), today
    elif period == "custom":
        if not data.get("date_from") or not data.get("date_to"):
            raise ControlledOperationError("DATE_RANGE_REQUIRED", "Okres custom wymaga date_from i date_to", status=DENIED)
        start, end = _iso_date(data["date_from"], "date_from"), _iso_date(data["date_to"], "date_to")
    else:
        raise ControlledOperationError("INVALID_PERIOD", "Nieprawidłowy okres", status=DENIED)
    if data.get("date_from") and period != "custom":
        start = _iso_date(data["date_from"], "date_from")
    if data.get("date_to") and period != "custom":
        end = _iso_date(data["date_to"], "date_to")
    if start and end and start > end:
        raise ControlledOperationError("INVALID_DATE_RANGE", "Początek okresu jest po końcu", status=DENIED)
    return (start.isoformat() if start else None, end.isoformat() if end else None)


def _money(value: Any) -> float | int:
    rounded = round(float(value or 0), 2)
    # JSON should carry whole monetary values as 123 rather than 123.0. The
    # runtime's numeric grounding compares literal number representations and
    # models naturally omit a redundant decimal zero in final answers.
    return int(rounded) if rounded.is_integer() else rounded


def _limit(data: Mapping[str, Any]) -> int:
    return int(data.get("limit") or 20)


def _order_totals(db: sqlite3.Connection, order_id: int) -> dict[str, dict[str, float]]:
    rows = db.execute(
        """SELECT UPPER(COALESCE(NULLIF(TRIM(oi.currency),''),NULLIF(TRIM(o.currency),''),'PLN')) currency,
                  SUM(oi.qty * COALESCE(oi.unit_net_price,0)) net,
                  SUM(oi.qty * COALESCE(oi.unit_gross_price,oi.unit_net_price,0)) gross
           FROM orders o LEFT JOIN order_items oi ON oi.order_id=o.id WHERE o.id=? GROUP BY 1""", (order_id,),
    ).fetchall()
    return {str(row["currency"]): {"net": _money(row["net"]), "gross": _money(row["gross"])} for row in rows if row["currency"]}


def _order_filter(data: Mapping[str, Any]) -> tuple[str | None, str | None, list[str], list[Any]]:
    """Build the same date and status predicates for order reads and aggregates."""
    start, end = _date_bounds(data)
    clauses, params = ["o.order_type='sale'"], []
    if data.get("customer_id"):
        clauses.append("o.customer_id=?"); params.append(int(data["customer_id"]))
    status = str(data.get("status") or "").strip().casefold()
    if status == "not_shipped":
        clauses.append("LOWER(o.status) NOT IN ('shipped','completed','cancelled')")
    elif status == "in_progress":
        clauses.append("LOWER(o.status) IN ('confirmed','issued','packed','packed_partial','in_delivery','partially_shipped')")
    elif status:
        clauses.append("LOWER(o.status)=?"); params.append(status)
    date_field = data.get('date_field') or 'created_at'
    if date_field not in {'created_at', 'packed_at', 'shipped_at'}:
        raise ControlledOperationError('INVALID_DATE_FIELD', 'Nieobsługiwana data zamówienia', status=DENIED)
    if date_field != 'created_at':
        clauses.append(f"TRIM(COALESCE(o.{date_field},''))<>''")
    if start:
        clauses.append(f"SUBSTR(TRIM(o.{date_field}),1,10)>=?"); params.append(start)
    if end:
        clauses.append(f"SUBSTR(TRIM(o.{date_field}),1,10)<=?"); params.append(end)
    return start, end, clauses, params


def _orders_search(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        _start, _end, clauses, params = _order_filter(data)
        if data.get("product_id"):
            clauses.append("EXISTS (SELECT 1 FROM order_items matched WHERE matched.order_id=o.id AND matched.product_id=?)")
            params.append(data["product_id"])
        query = " ".join(str(data.get("query") or "").split()).casefold()
        if query:
            clauses.append("(LOWER(o.order_no) LIKE ? OR LOWER(o.customer_name) LIKE ? OR LOWER(COALESCE(o.customer_email,'')) LIKE ?)")
            params.extend([f"%{query}%"] * 3)
        limit = _limit(data)
        date_field = data.get('date_field') or 'created_at'
        rows = db.execute(
            f"""SELECT o.*, COUNT(oi.id) item_lines, COALESCE(SUM(oi.qty),0) item_qty
                 FROM orders o LEFT JOIN order_items oi ON oi.order_id=o.id
                 WHERE {' AND '.join(clauses)} GROUP BY o.id ORDER BY o.{date_field} DESC,o.id DESC LIMIT ?""",
            (*params, limit + 1),
        ).fetchall()
        selected = rows[:limit]
        results = [{
            "id": int(r["id"]), "order_number": r["order_no"], "customer_id": r["customer_id"],
            "customer_name": r["customer_name"], "status": r["status"], "created_at": r["created_at"],
            "shipped_at": r['shipped_at'], "packed_at": r['packed_at'],
            "currency": str(r["currency"] or "PLN").upper(), "item_lines": int(r["item_lines"]),
            "item_qty": int(r["item_qty"]), "totals": _order_totals(db, int(r["id"])),
        } for r in selected]
        return {"ok": True, "results": results, "count": len(results), "truncated": len(rows) > limit}
    finally:
        if transaction_connection is None: db.close()


def _orders_summary(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        start, end, clauses, params = _order_filter(data)
        orders = db.execute(
            f"SELECT o.id,o.status,UPPER(COALESCE(NULLIF(TRIM(o.currency),''),'PLN')) currency "
            f"FROM orders o WHERE {' AND '.join(clauses)} ORDER BY o.id",
            params,
        ).fetchall()
        if not orders:
            return {"ok": True, "date_from": start, "date_to": end, "order_count": 0,
                    "total_units": 0, "by_currency": [], "statuses": []}
        order_ids = [int(row["id"]) for row in orders]
        items = db.execute(
            f"""SELECT oi.order_id,oi.qty,oi.unit_net_price,oi.unit_gross_price,
                       UPPER(COALESCE(NULLIF(TRIM(oi.currency),''),NULLIF(TRIM(o.currency),''),'PLN')) currency
                FROM order_items oi JOIN orders o ON o.id=oi.order_id
                WHERE oi.order_id IN ({','.join('?' for _ in order_ids)})""",
            order_ids,
        ).fetchall()
        units_by_order = {order_id: 0 for order_id in order_ids}
        currency_totals: dict[str, dict[str, Decimal]] = {}
        for order in orders:
            currency_totals.setdefault(str(order["currency"]), {"net": Decimal("0"), "gross": Decimal("0")})
        for item in items:
            qty = int(item["qty"] or 0)
            units_by_order[int(item["order_id"])] += qty
            totals = currency_totals.setdefault(str(item["currency"]), {"net": Decimal("0"), "gross": Decimal("0")})
            net = Decimal(str(item["unit_net_price"] or 0))
            gross = Decimal(str(item["unit_gross_price"] if item["unit_gross_price"] is not None else item["unit_net_price"] or 0))
            totals["net"] += Decimal(qty) * net
            totals["gross"] += Decimal(qty) * gross
        status_totals: dict[str, dict[str, int]] = {}
        for order in orders:
            status = str(order["status"] or "")
            bucket = status_totals.setdefault(status, {"order_count": 0, "total_units": 0})
            bucket["order_count"] += 1
            bucket["total_units"] += units_by_order[int(order["id"])]
        return {
            "ok": True, "date_from": start, "date_to": end,
            "order_count": len(orders), "total_units": sum(units_by_order.values()),
            "by_currency": [{"currency": currency, "total_net": _money(values["net"]),
                             "total_gross": _money(values["gross"])}
                            for currency, values in sorted(currency_totals.items())],
            "statuses": [{"status": status, **values} for status, values in sorted(status_totals.items())],
        }
    finally:
        if transaction_connection is None: db.close()


def _resolve_by_id_or_number(db, table: str, data, number_column: str):
    if bool(data.get("id")) == bool(str(data.get("number") or "").strip()):
        raise ControlledOperationError("IDENTIFIER_REQUIRED", "Podaj dokładnie jedno: id albo number", status=DENIED)
    if data.get("id"):
        return db.execute(f"SELECT * FROM {table} WHERE id=?", (data["id"],)).fetchone()
    return db.execute(f"SELECT * FROM {table} WHERE LOWER({number_column})=LOWER(?)", (str(data["number"]).strip(),)).fetchone()


def _orders_get(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        identifiers = int(bool(data.get("id"))) + int(bool(str(data.get("number") or "").strip())) + int(data.get("latest") is True)
        if identifiers != 1:
            raise ControlledOperationError("IDENTIFIER_REQUIRED", "Podaj dokładnie jedno: id, number albo latest=true", status=DENIED)
        if data.get("latest") is True:
            if data.get("customer_id"):
                row = db.execute("SELECT * FROM orders WHERE customer_id=? AND order_type='sale' ORDER BY created_at DESC,id DESC LIMIT 1",
                                 (int(data["customer_id"]),)).fetchone()
            else:
                row = db.execute("SELECT * FROM orders WHERE order_type='sale' ORDER BY created_at DESC,id DESC LIMIT 1").fetchone()
        else:
            row = _resolve_by_id_or_number(db, "orders", data, "order_no")
        if row is None or row["order_type"] != "sale": raise ControlledOperationError("ORDER_NOT_FOUND", "Nie znaleziono zamówienia", status=NOOP)
        record = {"id": int(row["id"]), "order_number": row["order_no"], "customer_id": row["customer_id"],
                  "customer_name": row["customer_name"], "status": row["status"], "note": row["note"],
                  "created_at": row["created_at"], "currency": str(row["currency"] or "PLN").upper(),
                  "tracking_number": row["tracking_no"], "carrier": row["carrier"],
                  "packed_at": row["packed_at"], "shipped_at": row["shipped_at"]}
        items = db.execute("""SELECT oi.id,oi.product_id,oi.sku,oi.qty,oi.unit_net_price,oi.unit_gross_price,
                                      UPPER(COALESCE(NULLIF(TRIM(oi.currency),''),NULLIF(TRIM(?),''),'PLN')) currency,
                                      p.model,p.name
                               FROM order_items oi LEFT JOIN products p ON p.id=oi.product_id
                               WHERE oi.order_id=? ORDER BY oi.id LIMIT 100""", (record.get("currency"), record["id"])).fetchall()
        record["items"] = [{**dict(i), "qty": int(i["qty"]), "unit_net_price": _money(i["unit_net_price"]),
                            "unit_gross_price": _money(i["unit_gross_price"])} for i in items]
        record["totals"] = _order_totals(db, record["id"])
        return {"ok": True, "record": record}
    finally:
        if transaction_connection is None: db.close()


def _overdue_ids(db, now=None) -> set[int]:
    return {int(row["id"]) for row in cash_flow_overdue_invoices(db, current_time=now or _business_now())}


def _invoice_view(row, overdue: bool) -> dict[str, Any]:
    currency = str(row["currency"] or row["order_currency"] or "PLN").upper()
    paid = bool(row["paid"])
    publication = str(row['publication_state'] or 'complete')
    complete = publication == 'complete'
    return {"id": int(row["id"]), "invoice_number": row["invoice_no"], "order_id": int(row["order_id"]) if row['order_id'] is not None else None,
            "customer_id": row["customer_id"],
            "buyer_name": row["buyer_name"], "issue_date": row["issue_date"], "due_date": row["payment_to"],
            "currency": currency, "total_net": _money(row["total_net"]), "total_gross": _money(row["total_gross"]),
            "paid": paid, "paid_at": row["paid_at"] or None,
            "publication_state": publication, "included_in_receivables": complete,
            "amount_outstanding": 0.0 if paid or not complete else _money(row["total_gross"]),
            "payment_status": "publication_incomplete" if not complete else "paid" if paid else "overdue" if overdue else "unpaid"}


def _invoice_rows(db, where="1=1", params=(), limit=51):
    return db.execute(f"""SELECT i.*,COALESCE(m.paid,0) paid,m.paid_at,m.invoice_items_json,
                                  COALESCE(i.currency,o.currency,'PLN') currency,
                                  COALESCE(o.currency,'PLN') order_currency,o.customer_id
                           FROM invoices i LEFT JOIN invoice_meta m ON m.invoice_id=i.id
                           LEFT JOIN orders o ON o.id=i.order_id WHERE {where}
                           ORDER BY i.issue_date DESC,i.id DESC LIMIT ?""", (*params, limit)).fetchall()


def _invoices_search(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        start, end = _date_bounds(data)
        clauses, params = ["1=1"], []
        query = " ".join(str(data.get("query") or "").split()).casefold()
        if data.get("customer_id"):
            clauses.append("o.customer_id=?"); params.append(int(data["customer_id"]))
        if query:
            compact_query = re.sub(r"\s+", "", query)
            clauses.append("(LOWER(i.invoice_no) LIKE ? OR REPLACE(LOWER(i.invoice_no),' ','') LIKE ? OR LOWER(COALESCE(i.buyer_name,'')) LIKE ? OR LOWER(COALESCE(i.buyer_tax_no,'')) LIKE ?)")
            params.extend([f"%{query}%", f"%{compact_query}%", f"%{query}%", f"%{query}%"])
        date_column = "i.payment_to" if data.get("date_field") == "due_date" else "i.issue_date"
        if start: clauses.append(f"SUBSTR(TRIM({date_column}),1,10)>=?"); params.append(start)
        if end: clauses.append(f"SUBSTR(TRIM({date_column}),1,10)<=?"); params.append(end)
        status = data.get("payment_status") or "all"
        if status != 'all': clauses.append("COALESCE(i.publication_state,'complete')='complete'")
        if status == "paid": clauses.append("COALESCE(m.paid,0)=1")
        elif status in {"unpaid", "overdue"}: clauses.append("COALESCE(m.paid,0)=0")
        limit = _limit(data); overdue_ids = _overdue_ids(db)
        rows = _invoice_rows(db, " AND ".join(clauses), params, limit=1001 if status == "overdue" else limit + 1)
        if status == "overdue": rows = [row for row in rows if int(row["id"]) in overdue_ids]
        selected = rows[:limit]
        return {"ok": True, "results": [_invoice_view(r, int(r["id"]) in overdue_ids) for r in selected],
                "count": len(selected), "truncated": len(rows) > limit}
    finally:
        if transaction_connection is None: db.close()


def _invoices_get(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        identifiers = int(bool(data.get("id"))) + int(bool(str(data.get("number") or "").strip())) + int(data.get("latest") is True)
        if identifiers != 1:
            raise ControlledOperationError("IDENTIFIER_REQUIRED", "Podaj dokładnie jedno: id, number albo latest=true", status=DENIED)
        if data.get("latest") is True:
            # created_at is written at the moment the invoice record is issued;
            # id resolves ties without interpreting the human invoice number.
            base = db.execute(
                """SELECT * FROM invoices
                   ORDER BY COALESCE(NULLIF(TRIM(created_at),''),issue_date) DESC,id DESC LIMIT 1"""
            ).fetchone()
        elif data.get("id"):
            base = db.execute("SELECT * FROM invoices WHERE id=?", (data["id"],)).fetchone()
        else:
            wanted = re.sub(r"\s+", "", str(data["number"])).casefold()
            base = next((row for row in db.execute("SELECT * FROM invoices ORDER BY id DESC").fetchall()
                         if re.sub(r"\s+", "", str(row["invoice_no"] or "")).casefold() == wanted), None)
        if base is None: raise ControlledOperationError("INVOICE_NOT_FOUND", "Nie znaleziono faktury", status=NOOP)
        rows = _invoice_rows(db, "i.id=?", (int(base["id"]),), 1)
        row = rows[0]; record = _invoice_view(row, int(row["id"]) in _overdue_ids(db))
        try:
            items = json.loads(row["invoice_items_json"] or "[]")
            if not isinstance(items, list): items = []
        except Exception: items = []
        record["items"] = sanitize_audit_data(items[:100])
        record["buyer_tax_no"] = row["buyer_tax_no"]
        record["payment_type"] = row["payment_type"]
        try:
            record['expected_version'] = invoice_payment_operations.version(int(row['id']),db)
            record['payment_write_available'] = True
        except ControlledOperationError as exc:
            record['payment_write_available'] = False
            record['payment_write_blocker'] = exc.safe_message
        import invoice_payment_sync
        record['payment_sync'] = invoice_payment_sync.status(invoice_payment_operations._backend, int(row['id']), db)
        return {"ok": True, "record": record}
    finally:
        if transaction_connection is None: db.close()


def _invoices_overdue(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        now = _business_now()
        if data.get("as_of"):
            requested = _iso_date(data["as_of"], "as_of")
            now = datetime.combine(requested, datetime.min.time(), tzinfo=WARSAW_TZ).replace(hour=12)
        query = " ".join(str(data.get("query") or "").split()).casefold()
        overdue = cash_flow_overdue_invoices(db, current_time=now)
        if data.get("customer_id"):
            customer_id = int(data["customer_id"])
            filtered = []
            for item in overdue:
                invoice = db.execute("SELECT order_id FROM invoices WHERE id=?", (int(item["id"]),)).fetchone()
                order = db.execute("SELECT customer_id FROM orders WHERE id=?", (invoice["order_id"],)).fetchone() if invoice else None
                if order and int(order["customer_id"] or 0) == customer_id:
                    filtered.append(item)
            overdue = filtered
        if query:
            overdue = [r for r in overdue if query in str(r.get("invoice_no") or "").casefold()
                       or query in str(r.get("buyer_name") or "").casefold()]
        limit = _limit(data); selected = overdue[:limit]
        results = []
        totals_by_currency = {}
        customers_by_name = {}
        for item in selected:
            rows = _invoice_rows(db, "i.id=?", (int(item["id"]),), 1)
            view = _invoice_view(rows[0], True); view["overdue_days"] = int(item["overdue_days"]); results.append(view)
            currency = view["currency"]
            summary = totals_by_currency.setdefault(currency, {"currency": currency, "invoice_count": 0, "amount_outstanding": 0.0})
            summary["invoice_count"] += 1
            summary["amount_outstanding"] = _money(summary["amount_outstanding"] + view["amount_outstanding"])
            customer_name = str(view.get("buyer_name") or "Bez klienta")
            customer = customers_by_name.setdefault(customer_name.casefold(), {
                "buyer_name": customer_name, "invoice_count": 0, "oldest_overdue_days": 0,
                "totals_by_currency": {},
            })
            customer["invoice_count"] += 1
            customer["oldest_overdue_days"] = max(customer["oldest_overdue_days"], view["overdue_days"])
            customer["totals_by_currency"][currency] = _money(
                customer["totals_by_currency"].get(currency, 0) + view["amount_outstanding"]
            )
        customers = sorted(customers_by_name.values(), key=lambda value: (-value["oldest_overdue_days"], value["buyer_name"].casefold()))
        return {"ok": True, "results": results, "count": len(results), "truncated": len(overdue) > limit,
                "totals_by_currency": totals_by_currency, "customer_count": len(customers), "customers": customers}
    finally:
        if transaction_connection is None: db.close()


def _customers_search(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        def searchable(value):
            value = " ".join(str(value or "").split()).casefold()
            return "".join(ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch))
        q = searchable(data["query"]); limit = _limit(data)
        tokens = q.split()
        registered = [dict(row) for row in db.execute(
            "SELECT id,name,nip,email,phone FROM customers ORDER BY name,id"
        ).fetchall()]
        # The Wyszukiwania screen also resolves identities from order e-mail/name.
        # Include those identities when the CRM row is missing from the local copy.
        order_identities = [dict(row) for row in db.execute(
            """SELECT customer_id AS id,customer_name AS name,'' AS nip,
                      customer_email AS email,customer_phone AS phone
                 FROM orders
                WHERE TRIM(COALESCE(customer_name,''))<>'' OR TRIM(COALESCE(customer_email,''))<>''
                ORDER BY created_at DESC,id DESC"""
        ).fetchall()]
        matches, seen = [], set()
        for row in registered + order_identities:
            fields = [searchable(row.get(key))
                      for key in ("name", "nip", "email", "phone")]
            haystack = " ".join(fields)
            compact_haystack = re.sub(r"[^\w]+", "", haystack, flags=re.UNICODE)
            compact_query = re.sub(r"[^\w]+", "", q, flags=re.UNICODE)
            if not (all(token in haystack for token in tokens)
                    or (len(compact_query) >= 3 and compact_query in compact_haystack)):
                continue
            identity = (("id", int(row["id"])) if row.get("id") is not None
                        else ("identity", fields[0], fields[2]))
            if identity in seen:
                continue
            seen.add(identity)
            matches.append({"id": int(row["id"]) if row.get("id") is not None else None,
                            "name": row.get("name") or row.get("email") or "", "nip": row.get("nip") or ""})
        selected = matches[:limit]
        return {"ok": True, "results": selected, "count": len(selected), "truncated": len(matches) > limit}
    finally:
        if transaction_connection is None: db.close()


def _inventory_summary(data, actor, correlation_id, transaction_connection=None):
    del data, actor, correlation_id
    if transaction_connection is not None:
        rows = build_replenishment_analysis(lambda: transaction_connection, today=_business_now().date())
    else:
        rows = build_replenishment_analysis(_factory(), today=_business_now().date())
    return {
        "ok": True,
        "product_count": len(rows),
        "stock_units": sum(int(row.get("stock_qty") or 0) for row in rows),
        "available_units": sum(int(row.get("available_qty") or 0) for row in rows),
        "reserved_units": sum(int(row.get("reserved_qty") or 0) for row in rows),
        "incoming_units": sum(int(row.get("incoming_qty") or 0) for row in rows),
    }


def _replenishment_ranking(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    if transaction_connection is not None:
        rows = build_replenishment_analysis(lambda: transaction_connection, today=_business_now().date())
    else:
        rows = build_replenishment_analysis(_factory(), today=_business_now().date())
    ranked = recommended_replenishments(rows, limit=max(10, len(rows)))
    limit = int(data.get("limit") or (50 if data.get("include_all") else 5))
    selected = ranked[:limit]
    # Return the exact rows calculated and filtered by inventory_analytics.
    return {"ok": True, "results": [dict(row) for row in selected],
            "count": len(selected), "truncated": len(ranked) > limit}


def search_entity_type(operation_name):
    if operation_name.startswith("customers."):
        return "customer"
    if operation_name in {"orders.search", "orders.get", "orders.fulfillment.state",
                          "orders.packing_list.preview", "shipping.requirements.get"}:
        return "order"
    if operation_name.startswith("inventory.product."):
        return "product"
    if operation_name.startswith("invoices.") and operation_name in {"invoices.search", "invoices.get"}:
        return "invoice"
    return None


def validate_resolved_entity_scope(operation_name, data, resolved, ambiguous):
    """Validate the model's fresh structured resolution; no parsing of user language."""
    if operation_name.startswith("orders.") or operation_name.startswith("shipping."):
        if "customer" in ambiguous or "order" in ambiguous:
            return "ENTITY_SCOPE_AMBIGUOUS", "Nie ustalono jednoznacznie klienta lub zamówienia. Najpierw doprecyzuj obiekt."
        target = int(data.get("order_id") or 0)
        if resolved.get("order") and target != int(resolved["order"]):
            return "ENTITY_SCOPE_CONFLICT", "Cel zapisu nie zgadza się z ostatnio odczytanym zamówieniem."
        if resolved.get("customer") and target:
            db = _factory()()
            try:
                row = db.execute("SELECT customer_id FROM orders WHERE id=?", (target,)).fetchone()
            finally:
                db.close()
            if not row or int(row["customer_id"] or 0) != int(resolved["customer"]):
                return "ENTITY_SCOPE_CONFLICT", "Zamówienie nie należy do ostatnio wskazanego klienta."
    if operation_name.startswith("invoices.") and not operation_name.endswith("search"):
        if "invoice" in ambiguous:
            return "ENTITY_SCOPE_AMBIGUOUS", "Nie ustalono jednoznacznie faktury."
        if resolved.get("invoice") and int(data.get("invoice_id") or 0) != int(resolved["invoice"]):
            return "ENTITY_SCOPE_CONFLICT", "Cel zapisu nie zgadza się z ostatnio odczytaną fakturą."
    if data.get("product_id"):
        if "product" in ambiguous:
            return "ENTITY_SCOPE_AMBIGUOUS", "Nie ustalono jednoznacznie produktu."
        if resolved.get("product") and int(data["product_id"]) != int(resolved["product"]):
            return "ENTITY_SCOPE_CONFLICT", "Produkt zapisu nie zgadza się z ostatnio odczytanym produktem."
    return None


def _orders_fulfillment_readiness(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db = transaction_connection or _factory()()
    try:
        rows = calculate_fulfillment_readiness(db)
        if data.get("order_id"):
            rows = [row for row in rows if row["order_id"] == int(data["order_id"])]
        limit = _limit(data)
        selected = rows[:limit]
        return {"ok": True, "results": selected, "count": len(selected),
                "ready_count": sum(1 for row in selected if row["ready"]), "truncated": len(rows) > limit}
    finally:
        if transaction_connection is None:
            db.close()


def _orders_customer_shipping_options(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db = transaction_connection or _factory()()
    try:
        return customer_shipping_options(db, data["customer"], _limit(data))
    finally:
        if transaction_connection is None:
            db.close()


def _china_order_view(row, *, item_count=0, total_units=0):
    from china_delivery_attention import readable_tracking_eta
    return {
        "id": int(row["id"]), "po_number": row["package_no"], "supplier": row["supplier"] or "",
        "order_status": row["status"] or "", "delivery_stage": row["tracking_status"] or "",
        "delivery_substatus": row["tracking_substatus"] or "", "tracking_eta": readable_tracking_eta(row["tracking_eta"]),
        "tracking_number": row["tracking"] or "", "carrier": row["tracking_carrier"] or "",
        "shipping_method": row["shipping_method"] or "", "ordered_at": row["ordered_at"] or "",
        "shipped_at": row["shipped_at"] or "", "arrived_at": row["arrived_at"] or "",
        "created_at": row["created_at"] or "", "item_count": int(item_count), "total_units": int(total_units),
    }


def _china_orders_search(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db = transaction_connection or _factory()()
    try:
        clauses, params = ["1=1"], []
        if data.get("status"):
            clauses.append("LOWER(COALESCE(cp.status,''))=?"); params.append(data["status"])
        if data.get("supplier"):
            clauses.append("LOWER(COALESCE(cp.supplier,''))=LOWER(?)"); params.append(data["supplier"].strip())
        if data.get("active_only") is True:
            clauses.append("LOWER(COALESCE(cp.status,'')) IN ('planned','ordered','shipped','problem')")
        if data.get("delivery_stage"):
            clauses.append("LOWER(COALESCE(cp.tracking_status,''))=LOWER(?)"); params.append(data["delivery_stage"].strip())
        if data.get("date_from"):
            clauses.append("SUBSTR(COALESCE(NULLIF(TRIM(cp.ordered_at),''),cp.created_at),1,10)>=?"); params.append(data["date_from"])
        if data.get("date_to"):
            clauses.append("SUBSTR(COALESCE(NULLIF(TRIM(cp.ordered_at),''),cp.created_at),1,10)<=?"); params.append(data["date_to"])
        query = str(data.get("query") or "").strip()
        if query:
            clauses.append("(LOWER(cp.package_no) LIKE LOWER(?) OR LOWER(COALESCE(cp.tracking,'')) LIKE LOWER(?))")
            params.extend([f"%{query}%", f"%{query}%"])
        limit = _limit(data)
        rows = db.execute(f"""SELECT cp.*,COUNT(ci.id) item_count,COALESCE(SUM(ci.qty),0) total_units
                              FROM china_packages cp LEFT JOIN china_items ci ON ci.package_id=cp.id
                              WHERE {' AND '.join(clauses)} GROUP BY cp.id
                              ORDER BY COALESCE(NULLIF(TRIM(cp.ordered_at),''),cp.created_at) DESC,cp.id DESC LIMIT ?""",
                          (*params, limit + 1)).fetchall()
        selected = rows[:limit]
        return {"ok": True, "results": [_china_order_view(row, item_count=row["item_count"], total_units=row["total_units"]) for row in selected],
                "count": len(selected), "truncated": len(rows) > limit}
    finally:
        if transaction_connection is None:
            db.close()


def _china_orders_get(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db = transaction_connection or _factory()()
    try:
        if bool(data.get("id")) == bool(str(data.get("number") or "").strip()):
            raise ControlledOperationError("IDENTIFIER_REQUIRED", "Podaj dokładnie jedno: id albo number", status=DENIED)
        if data.get("id"):
            row = db.execute("SELECT * FROM china_packages WHERE id=?", (data["id"],)).fetchone()
        else:
            row = db.execute("SELECT * FROM china_packages WHERE LOWER(package_no)=LOWER(?)", (data["number"].strip(),)).fetchone()
        if row is None:
            raise ControlledOperationError("CHINA_ORDER_NOT_FOUND", "Nie znaleziono China P/O", status=NOOP)
        items = db.execute("""SELECT ci.id,ci.product_id,ci.sku,ci.qty,p.model,p.name,ci.created_at
                              FROM china_items ci LEFT JOIN products p ON p.id=ci.product_id
                              WHERE ci.package_id=? ORDER BY ci.id""", (row["id"],)).fetchall()
        record = _china_order_view(row, item_count=len(items), total_units=sum(int(item["qty"] or 0) for item in items))
        record["items"] = [{"id": int(item["id"]), "product_id": int(item["product_id"]),
                            "sku": item["sku"], "model": item["model"], "name": item["name"],
                            "quantity": int(item["qty"] or 0), "created_at": item["created_at"] or ""} for item in items]
        return {"ok": True, "record": record}
    finally:
        if transaction_connection is None:
            db.close()


def _china_orders_summary(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db = transaction_connection or _factory()()
    try:
        scope = str(data.get("scope") or "active")
        active = ("planned", "ordered", "shipped", "problem")
        clauses, params = ["1=1"], []
        if scope == "active":
            clauses.append("LOWER(COALESCE(cp.status,'')) IN (?,?,?,?)"); params.extend(active)
        elif scope == "arrived":
            clauses.append("LOWER(COALESCE(cp.status,''))='arrived'")
        rows = db.execute(
            f"""SELECT cp.id,LOWER(COALESCE(cp.status,'')) status,COALESCE(SUM(ci.qty),0) units
                  FROM china_packages cp LEFT JOIN china_items ci ON ci.package_id=cp.id
                 WHERE {' AND '.join(clauses)} GROUP BY cp.id,cp.status""", params,
        ).fetchall()
        packages_by_status, pieces_by_status = {}, {}
        for row in rows:
            key = str(row["status"] or "unknown")
            packages_by_status[key] = packages_by_status.get(key, 0) + 1
            pieces_by_status[key] = pieces_by_status.get(key, 0) + int(row["units"] or 0)
        return {"ok": True, "scope": scope, "order_count": len(rows),
                "item_units": sum(int(row["units"] or 0) for row in rows),
                "by_status": packages_by_status, "packages_by_status": packages_by_status,
                "pieces_by_status": pieces_by_status,
                "pieces_excluding_planned": sum(
                    units for status, units in pieces_by_status.items() if status != "planned"
                )}
    finally:
        if transaction_connection is None: db.close()


def _packing_history_read(data):
    try:
        return packing_history.shipment_read(data, connection_factory=_factory())
    except packing_history.PackingHistoryError as exc:
        raise ControlledOperationError(exc.code, exc.safe_message) from exc


def _shipment_read(data, actor, correlation_id, transaction_connection=None):
    human = load_actor_context(actor.delegated_by_actor_id) if actor.delegated_by_actor_id else actor
    if actor.permission_decision('invoices.read') == PERMISSION_DENY or human is None or human.permission_decision('invoices.read') == PERMISSION_DENY:
        raise ControlledOperationError('PERMISSION_DENIED', 'Brak uprawnień do odczytu faktury wysyłki.', status=DENIED)
    packing_allowed = actor.permission_decision('packing.read') != PERMISSION_DENY and human.permission_decision('packing.read') != PERMISSION_DENY
    try:
        return shipment_read.read(data, connection_factory=_factory(), packing_allowed=packing_allowed)
    except shipment_read.ShipmentReadError as exc:
        raise ControlledOperationError('SHIPMENT_READ_UNRESOLVED', str(exc)) from exc


def _customers_get(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        row = db.execute("SELECT * FROM customers WHERE id=?", (data["customer_id"],)).fetchone()
        if row is None: raise ControlledOperationError("CUSTOMER_NOT_FOUND", "Nie znaleziono klienta", status=NOOP)
        record = {"id": int(row["id"]), "name": row["name"], "nip": row["nip"],
                  "language": row["language"], "price_list": row["price_list"]}
        record["order_count"] = int(db.execute("SELECT COUNT(*) FROM orders WHERE customer_id=? AND order_type='sale'", (row["id"],)).fetchone()[0])
        last_order = db.execute("SELECT id,order_no,status,created_at,currency FROM orders WHERE customer_id=? AND order_type='sale' ORDER BY created_at DESC,id DESC LIMIT 1", (row["id"],)).fetchone()
        record["last_order"] = ({"id": int(last_order["id"]), "order_number": last_order["order_no"],
                                 "status": last_order["status"], "created_at": last_order["created_at"],
                                 "currency": str(last_order["currency"] or "PLN").upper(),
                                 "totals": _order_totals(db, int(last_order["id"]))} if last_order else None)
        sums = db.execute("""SELECT UPPER(COALESCE(i.currency,o.currency,'PLN')) currency,COUNT(*) invoice_count,
                                    SUM(i.total_net) total_net,SUM(i.total_gross) total_gross,
                                    SUM(CASE WHEN COALESCE(m.paid,0)=1 THEN i.total_gross ELSE 0 END) paid_gross
                             FROM invoices i LEFT JOIN orders o ON o.id=i.order_id
                             LEFT JOIN invoice_meta m ON m.invoice_id=i.id
                             WHERE o.customer_id=? GROUP BY 1 ORDER BY 1""", (row["id"],)).fetchall()
        record["invoice_totals"] = [{"currency": r["currency"], "invoice_count": int(r["invoice_count"]),
                                     "total_net": _money(r["total_net"]), "total_gross": _money(r["total_gross"]),
                                     "paid_gross": _money(r["paid_gross"])} for r in sums]
        return {"ok": True, "record": record}
    finally:
        if transaction_connection is None: db.close()


def _sales_summary(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        start, end = _date_bounds(data, default_period="this_month")
        order_where, order_params = ["o.order_type='sale'"], []
        invoice_where, invoice_params = ["COALESCE(i.publication_state,'complete')='complete'"], []
        if start:
            order_where.append("SUBSTR(TRIM(o.created_at),1,10)>=?"); order_params.append(start)
            invoice_where.append("SUBSTR(TRIM(i.issue_date),1,10)>=?"); invoice_params.append(start)
        if end:
            order_where.append("SUBSTR(TRIM(o.created_at),1,10)<=?"); order_params.append(end)
            invoice_where.append("SUBSTR(TRIM(i.issue_date),1,10)<=?"); invoice_params.append(end)
        order_count = int(db.execute(f"SELECT COUNT(*) FROM orders o WHERE {' AND '.join(order_where)}", order_params).fetchone()[0])
        invoice_count = int(db.execute(f"SELECT COUNT(*) FROM invoices i WHERE {' AND '.join(invoice_where)}", invoice_params).fetchone()[0])
        rows = db.execute(f"""SELECT UPPER(COALESCE(i.currency,o.currency,'PLN')) currency,
                                      SUM(i.total_net) invoice_net,SUM(i.total_gross) invoice_gross,
                                      SUM(CASE WHEN COALESCE(m.paid,0)=1 THEN i.total_gross ELSE 0 END) paid_gross
                               FROM invoices i LEFT JOIN orders o ON o.id=i.order_id
                               LEFT JOIN invoice_meta m ON m.invoice_id=i.id
                               WHERE {' AND '.join(invoice_where)} GROUP BY 1 ORDER BY 1""", invoice_params).fetchall()
        currency_map = {r["currency"]: {"currency": r["currency"], "order_count": 0, "order_net": 0.0,
                        "order_gross": 0.0, "average_order_gross": 0.0,
                        "invoice_net": _money(r["invoice_net"]), "invoice_gross": _money(r["invoice_gross"]),
                        "paid_gross": _money(r["paid_gross"])} for r in rows}
        order_rows = db.execute(f"""SELECT currency,COUNT(*) order_count,SUM(order_net) order_net,SUM(order_gross) order_gross
            FROM (SELECT o.id,UPPER(COALESCE(NULLIF(TRIM(oi.currency),''),NULLIF(TRIM(o.currency),''),'PLN')) currency,
                         SUM(oi.qty*COALESCE(oi.unit_net_price,0)) order_net,
                         SUM(oi.qty*COALESCE(oi.unit_gross_price,oi.unit_net_price,0)) order_gross
                  FROM orders o LEFT JOIN order_items oi ON oi.order_id=o.id
                  WHERE {' AND '.join(order_where)} GROUP BY o.id,2) grouped GROUP BY currency ORDER BY currency""", order_params).fetchall()
        for r in order_rows:
            entry = currency_map.setdefault(r["currency"], {"currency": r["currency"], "invoice_net": 0.0,
                "invoice_gross": 0.0, "paid_gross": 0.0})
            entry.update({"order_count": int(r["order_count"]), "order_net": _money(r["order_net"]),
                          "order_gross": _money(r["order_gross"]),
                          "average_order_gross": _money(float(r["order_gross"] or 0) / max(1, int(r["order_count"])))})
        for entry in currency_map.values():
            entry.setdefault("order_count", 0); entry.setdefault("order_net", 0.0)
            entry.setdefault("order_gross", 0.0); entry.setdefault("average_order_gross", 0.0)
        by_currency = [currency_map[key] for key in sorted(currency_map)]
        top = db.execute(f"""SELECT COALESCE(NULLIF(TRIM(i.buyer_name),''),o.customer_name,'-') customer,
                                    UPPER(COALESCE(i.currency,o.currency,'PLN')) currency,
                                    COUNT(*) invoice_count,SUM(i.total_net) invoice_net
                             FROM invoices i LEFT JOIN orders o ON o.id=i.order_id
                             WHERE {' AND '.join(invoice_where)} GROUP BY 1,2 ORDER BY invoice_net DESC LIMIT 20""", invoice_params).fetchall()
        top_customers = [{"customer": r["customer"], "currency": r["currency"],
                          "invoice_count": int(r["invoice_count"]), "invoice_net": _money(r["invoice_net"])} for r in top]
        invoice_quantities = db.execute(f"""SELECT i.id,m.invoice_items_json,
            COALESCE(NULLIF(TRIM(i.buyer_name),''),o.customer_name,'-') customer,
            UPPER(COALESCE(i.currency,o.currency,'PLN')) currency
            FROM invoices i LEFT JOIN orders o ON o.id=i.order_id
            LEFT JOIN invoice_meta m ON m.invoice_id=i.id
            WHERE {' AND '.join(invoice_where)} ORDER BY i.id""", invoice_params).fetchall()
        quantities = {}
        for row in invoice_quantities:
            key = (row['customer'], row['currency'])
            entry = quantities.setdefault(key, {'customer':key[0], 'currency':key[1],
                                                'invoice_units':0, 'invoice_count':0})
            entry['invoice_units'] += invoice_sales_units(db, row['id'], row['invoice_items_json'])
            entry['invoice_count'] += 1
        quantity_ranking = sorted(quantities.values(),
                                  key=lambda row: (-row['invoice_units'], row['customer'], row['currency']))
        for entry in top_customers:
            entry['invoice_units'] = quantities[(entry['customer'], entry['currency'])]['invoice_units']
        return {"ok": True, "date_from": start, "date_to": end, "order_count": order_count,
                "invoice_count": invoice_count, "by_currency": by_currency, "top_customers": top_customers,
                "invoice_units": sum(row['invoice_units'] for row in quantity_ranking),
                "quantity_basis": "invoice_issue_date",
                "customer_count": len({row['customer'] for row in quantity_ranking}),
                "ranking_truncated": len(quantity_ranking) > 20,
                "top_customers_by_units": quantity_ranking[:20]}
    finally:
        if transaction_connection is None: db.close()


def _order_version(db, order_id):
    row = db.execute('SELECT version FROM internal_order_versions WHERE order_id=?', (order_id,)).fetchone()
    return int(row['version']) if row else 0


def _validate_order_write(db, data, actor, definition):
    trusted = _trusted_actor(actor)
    if any(trusted.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
        raise ControlledOperationError('PERMISSION_DENIED', 'Permission został odebrany', status=DENIED)
    if actor.delegated_by_actor_id:
        human = load_actor_context(actor.delegated_by_actor_id)
        if human is None or any(human.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
            raise ControlledOperationError('PERMISSION_DENIED', 'Inicjator utracił permission', status=DENIED)
    if db.execute('SELECT id FROM orders WHERE id=?', (data['order_id'],)).fetchone() is None:
        raise ControlledOperationError('ORDER_NOT_FOUND', 'Nie znaleziono zamówienia', status=CONFLICT)
    version = _order_version(db, data['order_id'])
    if version != data['expected_version']:
        raise ControlledOperationError('ENTITY_VERSION_CONFLICT',
            f'Wersja zamówienia zmieniła się. Aktualna expected_version={version}.', status=CONFLICT)
    if 'note' in data and not data['note'].strip():
        raise ControlledOperationError('INVALID_NOTE', 'Notatka nie może być pusta', status=DENIED)
    return version


def _inventory_version(db, product_id):
    row = db.execute('SELECT version FROM internal_inventory_versions WHERE product_id=?', (product_id,)).fetchone()
    return int(row['version']) if row else 0


def _human_actor_id(actor):
    return actor.delegated_by_actor_id or actor.actor_id


def _assert_count_conversation(db, actor, conversation_id):
    human_id = _human_actor_id(actor)
    row = db.execute('''SELECT conversation_id FROM internal_agent_conversations
                        WHERE conversation_id=? AND human_actor_id=? AND ai_actor_id=?''',
                     (conversation_id,human_id,actor.actor_id)).fetchone()
    if row is None:
        raise ControlledOperationError('CONVERSATION_ACCESS_DENIED','Rozmowa nie należy do bieżącego pracownika',status=DENIED)


def _assert_count_session(db, data, actor, *, require_open=True):
    import remanent_remote
    remanent_remote.ensure_ready(db)
    session = db.execute('SELECT * FROM internal_inventory_count_sessions WHERE session_id=?',
                         (data['count_session_id'],)).fetchone()
    if session is None:
        return None
    if session['created_by'] != _human_actor_id(actor):
        raise ControlledOperationError('COUNT_SESSION_ACCESS_DENIED','Sesja remanentu należy do innego pracownika',status=DENIED)
    conversation_id = data.get('conversation_id')
    if conversation_id and session['conversation_id'] != conversation_id:
        raise ControlledOperationError('COUNT_SESSION_ACCESS_DENIED','Sesja remanentu należy do innej rozmowy',status=DENIED)
    if require_open and session['status'] != 'OPEN':
        raise ControlledOperationError('COUNT_SESSION_CLOSED','Sesja remanentu nie jest otwarta',status=CONFLICT)
    if require_open and session['inventory_year'] is not None and session['phase'] != 'IN_PROGRESS':
        raise ControlledOperationError('COUNT_SESSION_DRAFT','Rozpocznij remanent na ekranie przed liczeniem',status=CONFLICT)
    return session


def _open_count_session(db, owner_id, conversation_id):
    """Only an explicitly selected yearly sheet belongs to this conversation."""
    import remanent_remote
    remanent_remote.ensure_ready(db)
    row = db.execute("""SELECT * FROM internal_inventory_count_sessions
                        WHERE created_by=? AND status='OPEN' AND inventory_year IS NOT NULL
                          AND phase='IN_PROGRESS' AND conversation_id=? ORDER BY created_at DESC LIMIT 1""",
                     (owner_id,conversation_id)).fetchone()
    if row:
        return row
    return db.execute("""SELECT * FROM internal_inventory_count_sessions
                         WHERE created_by=? AND conversation_id=? AND status='OPEN'
                           AND inventory_year IS NULL ORDER BY created_at DESC LIMIT 1""",
                      (owner_id, conversation_id)).fetchone()


def active_inventory_count_session(ai_actor, human_actor, conversation_id):
    """Resolve technical session state for the trusted runtime, never from user text."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor,ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR','Brak zaufanego właściciela sesji',status=DENIED)
    db=_factory()()
    try:
        _assert_count_conversation(db,ai,conversation_id)
        row=_open_count_session(db,human.actor_id,conversation_id)
        return str(row['session_id']) if row else ''
    finally: db.close()


def inventory_count_active_product(ai_actor, human_actor, conversation_id):
    """Only an open session, owned by this human and conversation, can supply a bare number."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        row = _open_count_session(db,human.actor_id,conversation_id)
        return int(row['active_product_id']) if row and row['active_product_id'] else None
    finally:
        db.close()


def _inventory_count_voice_snapshot(ai_actor, human_actor, conversation_id, *,
                                    include_context=False, defer_read_denial=False):
    """Fresh owned session snapshot; never reused across runtime turns."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    context_allowed = (ai.permission_decision('inventory.read') != PERMISSION_DENY
                       and human.permission_decision('inventory.read') != PERMISSION_DENY)
    if include_context and not context_allowed and not defer_read_denial:
        raise ControlledOperationError('PERMISSION_DENIED', 'Brak dostępu do liczenia', status=DENIED)
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        row = _open_count_session(db,human.actor_id,conversation_id)
        if not row:
            return None
        result = dict(row)
        pending = db.execute("SELECT status FROM internal_operation_executions WHERE approval_id=? LIMIT 1",
                             (row['pending_approval_id'],)).fetchone() if row['pending_approval_id'] else None
        result['pending_execution_status'] = pending['status'] if pending else None
        if include_context and not context_allowed:
            result['_context_read_denied'] = True
        elif include_context:
            # Read-only context shares this fresh owner/conversation/session check.
            # It is used only inside the current leased turn; writes revalidate.
            context = db.execute('''SELECT context_json FROM internal_inventory_voice_clarifications
                                   WHERE session_id=? AND conversation_id=?''',
                                 (row['session_id'], conversation_id)).fetchone()
            result['clarification'] = json.loads(context['context_json']) if context else {}
            import inventory_count_lifecycle
            result['timing'] = inventory_count_lifecycle.timing(db, row['session_id'])
        return result
    finally:
        db.close()


def inventory_count_voice_state(ai_actor, human_actor, conversation_id, *, include_context=False):
    """Read the durable voice step for this human's open count session."""
    return _inventory_count_voice_snapshot(ai_actor, human_actor, conversation_id,
                                           include_context=include_context)


def _inventory_count_runtime_snapshot(ai_actor, human_actor, conversation_id):
    """Runtime's initial lookup also serves its same-turn count branch.

    A non-counting message may use the active-session lookup without inventory
    read access. Do not load clarification/timing in that case; only the actual
    count branch consumes the denial marker. Business writes revalidate access.
    """
    return _inventory_count_voice_snapshot(ai_actor, human_actor, conversation_id,
                                           include_context=True, defer_read_denial=True)


def set_inventory_count_voice_state(ai_actor, human_actor, conversation_id, state,
                                    approval_id=None, *, defer_pending=False):
    """Commit a voice transition before a prompt can be sent to the user.

    The deterministic explicit-product path may defer the current decision.
    This only clears its dialog pointer; the approval and observation survive.
    """
    if state not in {'WAIT_PRODUCT', 'WAIT_APPROVAL'}:
        raise ValueError('Unsupported inventory voice transition')
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        session = _open_count_session(db,human.actor_id,conversation_id)
        if not session:
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND', 'Brak otwartej sesji remanentu', status=CONFLICT)
        if state == 'WAIT_APPROVAL':
            approval = db.execute("""SELECT a.status,a.operation,a.safe_payload
                                     FROM internal_conversation_approvals c
                                     JOIN internal_approval_requests a ON a.approval_id=c.approval_id
                                     WHERE c.approval_id=? AND c.conversation_id=? AND c.human_id=?""",
                                  (approval_id, conversation_id, human.actor_id)).fetchone()
            if (not approval or approval['status'] != 'PENDING'
                    or approval['operation'] != 'inventory.adjust'
                    or json.loads(approval['safe_payload']).get('count_session_id') != session['session_id']):
                raise ControlledOperationError('APPROVAL_NOT_PENDING',
                                               'Korekta nie oczekuje na decyzję.', status=CONFLICT)
        elif session['pending_approval_id'] and not defer_pending:
            pending = db.execute("SELECT status FROM internal_approval_requests WHERE approval_id=?",
                                 (session['pending_approval_id'],)).fetchone()
            if pending and pending['status'] == 'PENDING':
                raise ControlledOperationError('APPROVAL_PENDING',
                                               'Najpierw rozstrzygnij korektę.', status=CONFLICT)
        changed = db.execute("""UPDATE internal_inventory_count_sessions
                               SET voice_state=?,pending_approval_id=?,active_product_id=NULL
                               WHERE session_id=? AND status='OPEN'""",
                            (state, approval_id if state == 'WAIT_APPROVAL' else None,
                             session['session_id'])).rowcount
        if changed != 1:
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND', 'Brak otwartej sesji remanentu', status=CONFLICT)
        db.commit()
        return {'session_id': session['session_id'], 'voice_state': state,
                'pending_approval_id': approval_id if state == 'WAIT_APPROVAL' else None}
    finally:
        db.close()


def _voice_product_key(value):
    value = unicodedata.normalize('NFKD', str(value or '').casefold()).replace('ł', 'l')
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', ''.join(
        character for character in value if not unicodedata.combining(character))).split())


def resolve_inventory_voice_product(ai_actor, human_actor, conversation_id, query,
                                    *, prefix_hints=False, exact_only=False, allow_typo=False):
    """Resolve voice attributes conservatively from the actual catalog."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    if ai.permission_decision('inventory.read') == PERMISSION_DENY or human.permission_decision('inventory.read') == PERMISSION_DENY:
        raise ControlledOperationError('PERMISSION_DENIED', 'Brak dostępu do produktu', status=DENIED)
    needle = _voice_product_key(query)
    if len(needle) < 3:
        return []
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        if not _open_count_session(db,human.actor_id,conversation_id):
            return []
        rows = db.execute("""SELECT id,sku,model,name,ean FROM products
                             WHERE COALESCE(archived,0)=0""").fetchall()
        import inventory_voice_products
        return inventory_voice_products.resolve(rows, query, exact_only=exact_only)
    finally:
        db.close()


def read_inventory_voice_product(ai_actor, human_actor, conversation_id, product_id, expected_identity=''):
    """Fresh READ of only one product, its stock and its guarded local version."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    if ai.permission_decision('inventory.read') == PERMISSION_DENY or human.permission_decision('inventory.read') == PERMISSION_DENY:
        raise ControlledOperationError('PERMISSION_DENIED', 'Brak dostępu do produktu', status=DENIED)
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        if not _open_count_session(db,human.actor_id,conversation_id):
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND', 'Brak otwartej sesji remanentu', status=CONFLICT)
    finally:
        db.close()
    result = execute_business_operation(ai, 'inventory.count.get_expected', {'product_id':int(product_id)})
    if result.status != SUCCESS:
        raise ControlledOperationError(result.error_code, result.safe_error_message, status=result.status)
    product = result.data
    import inventory_voice_products
    if expected_identity and inventory_voice_products.match(dict(product, id=product_id), expected_identity) is None:
        raise ControlledOperationError('PRODUCT_CHANGED', 'Dane produktu zmieniły się. Podaj produkt ponownie.', status=CONFLICT)
    return product


def set_inventory_count_active_product(ai_actor, human_actor, conversation_id, product_id):
    """Remember one explicitly read product; never infer it from old conversation artifacts."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor, ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR', 'Brak zaufanego właściciela sesji', status=DENIED)
    if ai.permission_decision('inventory.read') == PERMISSION_DENY or human.permission_decision('inventory.read') == PERMISSION_DENY:
        raise ControlledOperationError('PERMISSION_DENIED', 'Brak dostępu do produktu', status=DENIED)
    db = _factory()()
    try:
        _assert_count_conversation(db, ai, conversation_id)
        if not db.execute('SELECT 1 FROM products WHERE id=? AND COALESCE(archived,0)=0',
                          (product_id,)).fetchone():
            raise ControlledOperationError('PRODUCT_NOT_FOUND', 'Nie znaleziono produktu', status=CONFLICT)
        session = _open_count_session(db,human.actor_id,conversation_id)
        changed = db.execute("""UPDATE internal_inventory_count_sessions
                               SET active_product_id=?,voice_state='WAIT_COUNT',pending_approval_id=NULL
                               WHERE session_id=? AND status='OPEN'""",
                             (product_id, session['session_id'] if session else '')).rowcount
        db.commit()
        return bool(changed)
    finally:
        db.close()


def resolve_inventory_count_product(ai_actor, human_actor, conversation_id, query):
    """Compatibility entry point: both callers share the catalog token matcher."""
    return resolve_inventory_voice_product(ai_actor, human_actor, conversation_id, query)


def inventory_adjustment_preview(ai_actor, human_actor, conversation_id, product_id):
    """Trusted user-facing preview for an adjustment approval in the active session."""
    ai = _trusted_actor(ai_actor)
    human = load_actor_context(human_actor.actor_id) if isinstance(human_actor,ActorContext) else None
    if human is None or human.actor_type != 'HUMAN' or ai.delegated_by_actor_id != human.actor_id:
        raise ControlledOperationError('UNTRUSTED_ACTOR','Brak zaufanego właściciela sesji',status=DENIED)
    db=_factory()()
    try:
        _assert_count_conversation(db,ai,conversation_id)
        session = _open_count_session(db,human.actor_id,conversation_id)
        row=db.execute('''SELECT p.sku,p.model,p.name,i.expected_quantity,i.counted_quantity,i.difference
                            FROM internal_inventory_count_sessions s
                            JOIN internal_inventory_count_items i ON i.session_id=s.session_id
                            JOIN products p ON p.id=i.product_id
                           WHERE s.created_by=? AND s.session_id=? AND s.status='OPEN'
                             AND i.product_id=? AND i.status='PENDING_ADJUSTMENT'
                           ORDER BY i.item_id DESC LIMIT 1''',
                       (human.actor_id,session['session_id'] if session else '',int(product_id))).fetchone()
        if row is None:
            raise ControlledOperationError('COUNT_DISCREPANCY_NOT_PENDING','Brak nierozwiązanej rozbieżności dla produktu',status=CONFLICT)
        import inventory_voice_products
        display_name=inventory_voice_products.display_name(row)
        return {'product_name':display_name,'from_quantity':int(row['expected_quantity']),
                'to_quantity':int(row['counted_quantity']),'difference':int(row['difference'])}
    finally:
        db.close()


def required_permissions(definition):
    return (definition.required_permission, *definition.additional_required_permissions)


def _assert_operation_permission(actor, definition):
    trusted = _trusted_actor(actor)
    if any(trusted.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
        raise ControlledOperationError('PERMISSION_DENIED', 'Permission został odebrany', status=DENIED)
    if actor.delegated_by_actor_id:
        human = load_actor_context(actor.delegated_by_actor_id)
        if human is None or any(human.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
            raise ControlledOperationError('PERMISSION_DENIED', 'Inicjator utracił permission', status=DENIED)


def _packing_readiness(db, order_id):
    order = db.execute('SELECT id,order_no,status,COALESCE(warehouse_issued,0) warehouse_issued FROM orders WHERE id=?', (order_id,)).fetchone()
    if order is None:
        raise ControlledOperationError('ORDER_NOT_FOUND', 'Nie znaleziono zamówienia', status=CONFLICT)
    result = next((item for item in calculate_fulfillment_readiness(db) if int(item['order_id']) == int(order_id)), None)
    if result is None:
        return {'ok':True,'order_id':int(order_id),'order_number':order['order_no'] or '',
                'order_status':order['status'] or '', 'ready':False, 'total_items':0,
                'total_units':0, 'missing_items':[], 'version':_order_version(db, order_id)}
    return {'ok':True,'order_id':int(order_id),'order_number':result['order_number'],
            'order_status':result['order_status'],'ready':bool(result['ready']),
            'total_items':int(result['total_items']),'total_units':int(result['total_units']),
            'missing_items':result['missing_items'],'version':_order_version(db, order_id)}


def _validate_warehouse_write(db, data, actor, definition):
    _assert_operation_permission(actor, definition)
    name = definition.operation_name
    if name.startswith('inventory.'):
        import inventory_count_lifecycle
        try:
            inventory_count_lifecycle.assert_storage(db)
        except ValueError as exc:
            raise ControlledOperationError('COUNT_STORAGE_NOT_DURABLE', str(exc), status=CONFLICT) from exc
    if name == 'inventory.count.session.start':
        _assert_count_conversation(db,actor,data['conversation_id'])
        return None
    if name in {'inventory.count.record','inventory.adjust','inventory.count.keep_result'}:
        row = db.execute('SELECT p.id,COALESCE(s.qty,0) qty FROM products p LEFT JOIN stock s ON s.product_id=p.id WHERE p.id=?',
                         (data['product_id'],)).fetchone()
        if row is None:
            raise ControlledOperationError('PRODUCT_NOT_FOUND', 'Nie znaleziono produktu', status=CONFLICT)
        version = _inventory_version(db, data['product_id'])
        if version != data['expected_version']:
            raise ControlledOperationError('ENTITY_VERSION_CONFLICT',
                f'Stan produktu zmienił się. Aktualna expected_version={version}.', status=CONFLICT)
        session = _assert_count_session(db,data,actor)
        if name in {'inventory.adjust','inventory.count.keep_result'}:
            item = db.execute("SELECT * FROM internal_inventory_count_items WHERE session_id=? AND product_id=? AND status<>'SUPERSEDED'",
                              (data['count_session_id'],data['product_id'])).fetchone()
            if item is None or item['status'] != 'PENDING_ADJUSTMENT':
                raise ControlledOperationError('COUNT_DISCREPANCY_NOT_PENDING', 'Brak nierozwiązanej rozbieżności dla produktu', status=CONFLICT)
            if int(item['stock_version']) != version:
                raise ControlledOperationError('ENTITY_VERSION_CONFLICT',
                    f'Stan produktu zmienił się. Aktualna expected_version={version}.', status=CONFLICT)
            # Checked both before preparing the approval and inside the execution transaction.
            if name == 'inventory.adjust' and item['counted_quantity'] < row['qty']:
                from stock_availability import display_reserved_quantities
                on_display = display_reserved_quantities(db).get(data['product_id'], 0)
                if item['counted_quantity'] < on_display:
                    raise ControlledOperationError('COUNT_BELOW_DISPLAY_QTY',
                        f'Na ekspozytorach jest {on_display} szt. Podaj łączny stan razem z ekspozytorami.', status=CONFLICT)
        return version
    if name in {'inventory.count.complete','inventory.count.pause','inventory.count.resume'}:
        session = _assert_count_session(db,data,actor)
        if session is None:
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND', 'Nie znaleziono sesji remanentu', status=CONFLICT)
        return None
    if name == 'orders.packing.shortage.report':
        row = db.execute('SELECT 1 FROM order_items WHERE order_id=? AND product_id=? LIMIT 1',
                         (data['order_id'],data['product_id'])).fetchone()
        if row is None:
            raise ControlledOperationError('ORDER_ITEM_NOT_FOUND', 'Produkt nie należy do zamówienia', status=CONFLICT)
        return _order_version(db, data['order_id'])
    if name == 'orders.packing.confirm':
        if data['human_confirmed'] is not True:
            raise ControlledOperationError('PHYSICAL_CONFIRMATION_REQUIRED', 'Wymagane jest potwierdzenie fizycznego spakowania', status=DENIED)
        order = db.execute('SELECT status FROM orders WHERE id=?', (data['order_id'],)).fetchone()
        if order is None:
            raise ControlledOperationError('ORDER_NOT_FOUND', 'Nie znaleziono zamówienia', status=CONFLICT)
        version = _order_version(db, data['order_id'])
        if version != data['expected_version']:
            raise ControlledOperationError('ENTITY_VERSION_CONFLICT',
                f'Zamówienie zmieniło się. Aktualna expected_version={version}.', status=CONFLICT)
        if str(order['status'] or '').lower() not in {'new','pending','unconfirmed','confirmed','packed_partial','partially_shipped'}:
            raise ControlledOperationError('ORDER_NOT_PACKABLE', 'Status zamówienia nie pozwala na potwierdzenie pakowania', status=CONFLICT)
        if not _packing_readiness(db, data['order_id'])['ready']:
            raise ControlledOperationError('ORDER_NOT_READY', 'Zamówienie nie jest kompletne według aktualnego stanu', status=CONFLICT)
        return version
    raise ControlledOperationError('REGISTRY_INCONSISTENT', 'Brak walidacji operacji magazynowej', status=DENIED)


def _validate_local_write(db, data, actor, definition):
    if definition.operation_name in invoice_payment_operations.WRITES:
        return invoice_payment_operations.validate(db,data,actor,definition)
    if definition.operation_name in ORDER_WRITES:
        return _validate_order_write(db, data, actor, definition)
    if definition.operation_name in WAREHOUSE_WRITES:
        return _validate_warehouse_write(db, data, actor, definition)
    current = db.execute('SELECT version FROM internal_versioned_resources WHERE resource_id=?',
                         (data['resource_id'],)).fetchone()
    return int(current['version']) if current else None


def _inventory_count_expected(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    if _voice_inventory_refresh and transaction_connection is None:
        _voice_inventory_refresh(int(data["product_id"]))
    db = transaction_connection or _factory()()
    try:
        row = db.execute('SELECT p.id,p.sku,p.model,p.name,p.ean,COALESCE(s.qty,0) qty FROM products p LEFT JOIN stock s ON s.product_id=p.id WHERE p.id=? AND COALESCE(p.archived,0)=0',
                         (data['product_id'],)).fetchone()
        if row is None:
            raise ControlledOperationError('PRODUCT_NOT_FOUND', 'Nie znaleziono produktu', status=CONFLICT)
        return {'ok':True,'product_id':int(row['id']),'sku':row['sku'] or '',
                'model':row['model'] or '', 'name':row['name'] or '', 'ean':row['ean'] or '',
                'expected_quantity':max(0,int(row['qty'] or 0)),
                'version':_inventory_version(db,data['product_id']),'status':'READY'}
    finally:
        if transaction_connection is None: db.close()


def _inventory_count_session_start(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection; human_id=_human_actor_id(actor)
    import inventory_count_lifecycle as lifecycle
    selected = data.get('count_session_id')
    remanent = db.execute("SELECT * FROM internal_inventory_count_sessions WHERE session_id=?",
                         (selected,)).fetchone() if selected else None
    if selected:
        if not remanent or remanent['created_by'] != human_id:
            raise ControlledOperationError('COUNT_SESSION_ACCESS_DENIED','Nie masz dostępu do wskazanego spisu.',status=DENIED)
        if remanent['status'] != 'OPEN' or remanent['phase'] != 'IN_PROGRESS':
            raise ControlledOperationError('COUNT_SESSION_DRAFT','Najpierw rozpocznij wybrany spis na ekranie.',status=CONFLICT)
        if remanent['conversation_id'] not in ('', data['conversation_id']):
            raise ControlledOperationError('COUNT_SESSION_IN_USE','Spis jest powiązany z inną rozmową. Odłącz ją na ekranie spisu.',status=CONFLICT)
    if remanent:
        session_id = str(remanent['session_id'])
        db.execute('UPDATE internal_inventory_count_sessions SET conversation_id=? WHERE session_id=?', (data['conversation_id'],session_id))
        lifecycle.event(db,session_id,human_id,'resume')
        record_audit_event('inventory.count.session.start',result=SUCCESS,actor_context=actor,
            entity_type='inventory_count_session',entity_id=session_id,correlation_id=correlation_id,
            after_state={'status':'OPEN','created_by':human_id},transaction_connection=db)
        return {'ok':True,'count_id':session_id,'status':'OPEN'}
    bound = _open_count_session(db,human_id,data['conversation_id'])
    if bound:
        lifecycle.event(db,bound['session_id'],human_id,'resume')
        return {'ok':True,'count_id':bound['session_id'],'status':'OPEN'}
    existing=db.execute("""SELECT session_id FROM internal_inventory_count_sessions
                           WHERE created_by=? AND conversation_id=? AND status='OPEN'
                           ORDER BY created_at DESC LIMIT 1""",(human_id,data['conversation_id'])).fetchone()
    if existing:
        session_id=str(existing['session_id'])
    else:
        session_id=str(uuid.uuid4())
        try:
            db.execute('''INSERT INTO internal_inventory_count_sessions(
                          session_id,status,created_by,conversation_id,created_at) VALUES(?,'OPEN',?,?,?)''',
                       (session_id,human_id,data['conversation_id'],_now()))
        except sqlite3.IntegrityError:
            row=db.execute("""SELECT session_id FROM internal_inventory_count_sessions
                              WHERE created_by=? AND conversation_id=? AND status='OPEN'""",
                           (human_id,data['conversation_id'])).fetchone()
            if not row: raise
            session_id=str(row['session_id'])
    lifecycle.event(db,session_id,human_id,'start' if not existing else 'resume')
    record_audit_event('inventory.count.session.start',result=SUCCESS,actor_context=actor,
        entity_type='inventory_count_session',entity_id=session_id,correlation_id=correlation_id,
        after_state={'status':'OPEN','conversation_id':data['conversation_id'],'created_by':human_id},
        transaction_connection=db)
    return {'ok':True,'count_id':session_id,'status':'OPEN'}


def _inventory_count_summary(data, actor, correlation_id, transaction_connection=None):
    del correlation_id
    db = transaction_connection or _factory()()
    try:
        session = _assert_count_session(db,data,actor,require_open=False)
        if session is None:
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND', 'Nie znaleziono sesji remanentu', status=CONFLICT)
        rows = db.execute('''SELECT i.*,p.sku,p.model,p.name
                               FROM internal_inventory_count_items i JOIN products p ON p.id=i.product_id
                              WHERE i.session_id=? AND i.status<>'SUPERSEDED' ORDER BY i.product_id''',
                          (data['count_session_id'],)).fetchall()
        items = [{'product_id':int(r['product_id']),'expected_quantity':int(r['expected_quantity']),
                  'counted_quantity':int(r['counted_quantity']),'difference':int(r['difference']),
                  'version':int(r['stock_version']),'status':r['status'],'sku':r['sku'] or '',
                  'model':r['model'] or '','name':r['name'] or ''} for r in rows]
        offset, limit = int(data.get('offset',0)), int(data.get('limit',200))
        import inventory_count_lifecycle
        return {'ok':True,'count_id':data['count_session_id'],'status':session['status'],
                'timing':inventory_count_lifecycle.timing(db,data['count_session_id']),
                'total_current_items':len(items), 'next_offset':offset+limit if offset+limit<len(items) else None,
                'matched_count':sum(i['status']=='MATCHED' for i in items),
                'variance_count':sum(i['difference']!=0 for i in items if i['status'] != 'SUPERSEDED'),
                'adjusted_count':sum(i['status']=='ADJUSTED' for i in items),
                'unresolved_count':sum(i['status']=='PENDING_ADJUSTMENT' for i in items),
                'positive_units':sum(max(0,i['difference']) for i in items if i['status'] != 'SUPERSEDED'),
                'negative_units':sum(max(0,-i['difference']) for i in items if i['status'] != 'SUPERSEDED'),'items':items[offset:offset+limit]}
    finally:
        if transaction_connection is None: db.close()


def _inventory_count_record(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection; now=_now(); human_id=_human_actor_id(actor)
    import inventory_recount
    import inventory_count_lifecycle

    session = _assert_count_session(db, data, actor)
    if session is None:
        raise ControlledOperationError('COUNT_SESSION_NOT_FOUND','Nie znaleziono sesji remanentu',status=CONFLICT)
    if inventory_count_lifecycle.timing(db, data['count_session_id']).get('paused'):
        raise ControlledOperationError('COUNT_SESSION_PAUSED','Liczenie jest wstrzymane. Najpierw wznów tę sesję.',status=CONFLICT)
    snapshot = None
    if session['inventory_year'] is not None:
        snapshot = db.execute('''SELECT document_stock,last_inventory_count FROM internal_remanent_snapshots
                                 WHERE session_id=? AND product_id=?''',
                              (data['count_session_id'],data['product_id'])).fetchone()
        if snapshot is None:
            raise ControlledOperationError('COUNT_PRODUCT_NOT_IN_SNAPSHOT',
                'Produkt nie należy do zamrożonego arkusza remanentu',status=CONFLICT)
    inventory_recount.supersede(db, data['count_session_id'], data['product_id'])
    data = dict(data, expected_version=_inventory_version(db, data['product_id']))
    db.execute('''INSERT OR IGNORE INTO internal_inventory_count_sessions(
                  session_id,status,created_by,conversation_id,created_at) VALUES(?,?,?,?,?)''',
               (data['count_session_id'],'OPEN',human_id,data.get('conversation_id',''),now))
    stock_row=db.execute('''SELECT p.sku,p.model,p.name,COALESCE(s.qty,0) qty
                              FROM products p LEFT JOIN stock s ON s.product_id=p.id WHERE p.id=?''',
                         (data['product_id'],)).fetchone()
    expected=int(stock_row['qty']) if stock_row else 0
    difference=int(data['counted_quantity'])-expected
    status='MATCHED' if difference==0 else 'PENDING_ADJUSTMENT'
    try:
        cur=db.execute('''INSERT INTO internal_inventory_count_items(session_id,product_id,expected_quantity,counted_quantity,difference,stock_version,status,note,created_by,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?)''',(data['count_session_id'],data['product_id'],expected,data['counted_quantity'],difference,
                          data['expected_version'],status,data.get('note'),human_id,now))
    except sqlite3.IntegrityError:
        raise ControlledOperationError('COUNT_ALREADY_RECORDED','Produkt został już policzony w tej sesji',status=CONFLICT)
    db.execute("""UPDATE internal_inventory_count_sessions
                  SET active_product_id=NULL,voice_state='WAIT_PRODUCT',pending_approval_id=NULL
                  WHERE session_id=?""",
               (data['count_session_id'],))
    record_audit_event('inventory.count.record',result=SUCCESS,actor_context=actor,entity_type='product',entity_id=str(data['product_id']),
        correlation_id=correlation_id,expected_version=data['expected_version'],entity_version_before=data['expected_version'],
        entity_version_after=data['expected_version'],after_state={'count_item_id':cur.lastrowid,'expected_quantity':expected,
        'counted_quantity':data['counted_quantity'],'difference':difference,'basis':'physical_count'},transaction_connection=db)
    return {'ok':True,'product_id':data['product_id'],'sku':stock_row['sku'] or '',
            'model':stock_row['model'] or '','name':stock_row['name'] or '',
            'count_id':data['count_session_id'],
            'expected_quantity':expected,'counted_quantity':data['counted_quantity'],'difference':difference,
            'version':data['expected_version'],'status':status,
            'document_stock':snapshot['document_stock'] if snapshot else None,
            'last_inventory_count':snapshot['last_inventory_count'] if snapshot else None,
            'difference_document_vs_count':int(data['counted_quantity'])-int(snapshot['document_stock'])
                if snapshot and snapshot['document_stock'] is not None else None}


def _inventory_count_complete(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection
    import inventory_count_lifecycle
    if db.execute('''SELECT 1 FROM internal_inventory_count_sessions WHERE session_id=?
                     AND inventory_year IS NOT NULL''',(data['count_session_id'],)).fetchone():
        raise ControlledOperationError('REMANENT_CLOSE_ON_SCREEN',
            'Zamknij pełny remanent na ekranie po sprawdzeniu danych źródłowych',status=CONFLICT)
    unresolved, active_approvals = inventory_count_lifecycle.unresolved(db,data['count_session_id'])
    if unresolved or active_approvals:
        raise ControlledOperationError('UNRESOLVED_DISCREPANCIES','Nie można zakończyć remanentu z nierozwiązanymi rozbieżnościami',status=CONFLICT)
    from inventory_count_review import missing_products, review_id
    # In the same write transaction as closing: a stale review cannot skip new stock.
    sid = data['count_session_id']
    missing = missing_products(db, sid)
    if missing and (actor.actor_type != 'HUMAN' or data.get('reviewed_omissions') != review_id(sid, missing)):
        raise ControlledOperationError('UNCOUNTED_STOCK',
            f'Pozostały niepoliczone produkty z dodatnim stanem ({len(missing)} SKU). Spis pozostaje otwarty. Sprawdź listę pominiętych produktów.',
            status=CONFLICT)
    db.execute("""UPDATE internal_inventory_count_sessions SET status='COMPLETED',active_product_id=NULL,
                  voice_state='WAIT_PRODUCT',pending_approval_id=NULL,completed_at=?,phase=?
                  WHERE session_id=? AND status='OPEN'""", (_now(),'PARTIAL' if missing else 'COMPLETED',sid))
    inventory_count_lifecycle.event(db,data['count_session_id'],_human_actor_id(actor),'complete')
    record_audit_event('inventory.count.complete',result=SUCCESS,actor_context=actor,entity_type='inventory_count_session',entity_id=data['count_session_id'],
        correlation_id=correlation_id,before_state={'status':'OPEN'},after_state={'status':'COMPLETED','omitted_skus':len(missing)},transaction_connection=db)
    return {'ok':True,'count_id':data['count_session_id'],'status':'COMPLETED'}


def _inventory_count_history(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection or _factory()()
    try:
        if _assert_count_session(db,data,actor,require_open=False) is None:
            raise ControlledOperationError('COUNT_SESSION_NOT_FOUND','Brak sesji.',status=CONFLICT)
        limit = int(data.get('limit',200))
        rows = [dict(row) for row in db.execute('''SELECT i.*,p.sku FROM internal_inventory_count_items i
            LEFT JOIN products p ON p.id=i.product_id WHERE i.session_id=? AND i.item_id>?
            ORDER BY i.item_id LIMIT ?''', (data['count_session_id'],int(data.get('after_item_id',0)),limit+1))]
        return {'ok':True,'count_id':data['count_session_id'],'items':rows[:limit],
                'next_cursor': rows[limit-1]['item_id'] if len(rows)>limit else None}
    finally:
        if transaction_connection is None: db.close()


def _inventory_count_activity(data, actor, correlation_id, transaction_connection=None, *, action):
    import inventory_count_lifecycle
    db = transaction_connection
    timing = inventory_count_lifecycle.event(db,data['count_session_id'],_human_actor_id(actor),action)
    record_audit_event('inventory.count.'+action,result=SUCCESS,actor_context=actor,
        entity_type='inventory_count_session',entity_id=data['count_session_id'],correlation_id=correlation_id,
        after_state=timing,transaction_connection=db)
    return {'ok':True,'count_id':data['count_session_id'],'status':'PAUSED' if action=='pause' else 'OPEN','timing':timing}


def _inventory_count_keep_result(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection
    import inventory_recount
    # Cancelling stale authorization and retaining the observation are one transaction.
    inventory_recount.cancel_adjustments(db,data['count_session_id'],data['product_id'])
    db.execute("UPDATE internal_inventory_count_items SET status='COUNT_ONLY' WHERE session_id=? AND product_id=? AND status='PENDING_ADJUSTMENT'",
               (data['count_session_id'],data['product_id']))
    db.execute("UPDATE internal_inventory_count_sessions SET pending_approval_id=NULL,active_product_id=NULL,voice_state='WAIT_PRODUCT' WHERE session_id=?",
               (data['count_session_id'],))
    record_audit_event('inventory.count.keep_result',result=SUCCESS,actor_context=actor,
        entity_type='product',entity_id=str(data['product_id']),correlation_id=correlation_id,
        after_state={'count_session_id':data['count_session_id'],'status':'COUNT_ONLY','stock_changed':False},transaction_connection=db)
    return {'ok':True,'count_id':data['count_session_id'],'product_id':data['product_id'],'status':'COUNT_ONLY'}


def _inventory_adjust(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection
    item=db.execute('''SELECT i.*,p.sku,p.model,p.name
                         FROM internal_inventory_count_items i JOIN products p ON p.id=i.product_id
                        WHERE i.session_id=? AND i.product_id=? AND i.status<>'SUPERSEDED' ''',
                    (data['count_session_id'],data['product_id'])).fetchone()
    stock_row=db.execute('SELECT COALESCE(qty,0) qty FROM stock WHERE product_id=?',(data['product_id'],)).fetchone()
    old=int(stock_row['qty']) if stock_row else 0
    new=int(item['counted_quantity']); delta=new-old; now=_now()
    cur=db.execute('UPDATE stock SET qty=? WHERE product_id=?',(new,data['product_id']))
    if cur.rowcount != 1:
        db.execute('INSERT INTO stock(product_id,qty) VALUES(?,?)',(data['product_id'],new))
    db.execute('INSERT INTO stock_adjustments(product_id,old_qty,new_qty,delta,mode,created_at) VALUES(?,?,?,?,?,?)',
               (data['product_id'],old,new,delta,'inventory_count',now))
    db.execute("UPDATE internal_inventory_count_items SET status='ADJUSTED',adjusted_at=? WHERE session_id=? AND product_id=? AND status='PENDING_ADJUSTMENT'",
               (now,data['count_session_id'],data['product_id']))
    version=_inventory_version(db,data['product_id'])
    record_audit_event('inventory.adjust',result=SUCCESS,actor_context=actor,entity_type='product',entity_id=str(data['product_id']),
        correlation_id=correlation_id,expected_version=data['expected_version'],entity_version_before=data['expected_version'],entity_version_after=version,
        before_state={'quantity':old},after_state={'quantity':new,'difference':delta,'basis':'approved_physical_count','count_session_id':data['count_session_id']},transaction_connection=db)
    return {'ok':True,'product_id':data['product_id'],'sku':item['sku'] or '',
            'model':item['model'] or '','name':item['name'] or '',
            'count_id':data['count_session_id'],
            'expected_quantity':old,'counted_quantity':new,'difference':delta,'version':version,'status':'ADJUSTED'}


def _orders_packing_check(data, actor, correlation_id, transaction_connection=None):
    del actor, correlation_id
    db=transaction_connection or _factory()()
    try: return _packing_readiness(db,data['order_id'])
    finally:
        if transaction_connection is None: db.close()


def _packing_shortage_report(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection
    cur=db.execute('INSERT INTO internal_packing_shortages(order_id,product_id,missing_quantity,note,reported_by,created_at) VALUES(?,?,?,?,?,?)',
        (data['order_id'],data['product_id'],data['missing_quantity'],data.get('note'),_human_actor_id(actor),_now()))
    record_audit_event('orders.packing.shortage.report',result=SUCCESS,actor_context=actor,entity_type='order',entity_id=str(data['order_id']),
        correlation_id=correlation_id,after_state={'shortage_id':cur.lastrowid,'product_id':data['product_id'],
        'missing_quantity':data['missing_quantity'],'basis':'physical_packing_report'},transaction_connection=db)
    return {'ok':True,'order_id':data['order_id'],'product_id':data['product_id'],'shortage_id':cur.lastrowid,'status':'REPORTED'}


def _packing_confirm(data, actor, correlation_id, transaction_connection=None):
    db=transaction_connection
    before=db.execute('SELECT status FROM orders WHERE id=?',(data['order_id'],)).fetchone()['status']
    now=_now()
    db.execute("UPDATE orders SET status='packed',packed_at=? WHERE id=?",(now,data['order_id']))
    version=_order_version(db,data['order_id'])
    record_audit_event('orders.packing.confirm',result=SUCCESS,actor_context=actor,entity_type='order',entity_id=str(data['order_id']),
        correlation_id=correlation_id,expected_version=data['expected_version'],entity_version_before=data['expected_version'],entity_version_after=version,
        before_state={'status':before},after_state={'status':'packed','packed_at':now,'stock_changed':False,'basis':'human_physical_confirmation'},transaction_connection=db)
    return {'ok':True,'order_id':data['order_id'],'status':'packed','version':version,'ready':True}


def _order_note_add(data, actor, correlation_id, transaction_connection=None):
    db = transaction_connection
    cursor = db.execute('INSERT INTO internal_order_notes(order_id,note,actor_id,created_at) VALUES(?,?,?,?)',
        (data['order_id'], data['note'], actor.actor_id, _now()))
    record_audit_event('orders.internal_note.add', result=SUCCESS, actor_context=actor,
        entity_type='order', entity_id=str(data['order_id']), correlation_id=correlation_id,
        expected_version=data['expected_version'], entity_version_before=data['expected_version'],
        entity_version_after=_order_version(db, data['order_id']),
        after_state={'note_id': cursor.lastrowid}, transaction_connection=db)
    return {'ok': True, 'order_id': data['order_id'], 'note_id': cursor.lastrowid,
            'version': _order_version(db, data['order_id'])}


def _order_transition(data, actor, correlation_id, transaction_connection=None):
    if _order_status_handler is None:
        raise ControlledOperationError('HANDLER_NOT_CONFIGURED', 'Brak helpera statusu')
    before = transaction_connection.execute('SELECT status FROM orders WHERE id=?', (data['order_id'],)).fetchone()['status']
    _order_status_handler(transaction_connection, data['order_id'], data['target_status'])
    record_audit_event('orders.status.transition', result=SUCCESS, actor_context=actor,
        entity_type='order', entity_id=str(data['order_id']), correlation_id=correlation_id,
        expected_version=data['expected_version'], entity_version_before=data['expected_version'],
        entity_version_after=_order_version(transaction_connection, data['order_id']),
        before_state={'status': before}, after_state={'status': data['target_status']},
        transaction_connection=transaction_connection)
    return {'ok': True, 'order_id': data['order_id'], 'status': data['target_status'],
            'version': _order_version(transaction_connection, data['order_id'])}


def _pilot_change(data, actor, correlation_id, transaction_connection=None):
    if transaction_connection is None:
        raise ControlledOperationError("TRANSACTION_REQUIRED", "Pilot wymaga wspólnej transakcji")
    db = transaction_connection
    current = db.execute(
        "SELECT * FROM internal_versioned_resources WHERE resource_id=?", (data["resource_id"],)
    ).fetchone()
    if current is None:
        raise ControlledOperationError("RESOURCE_NOT_FOUND", "Nie znaleziono zasobu", status=CONFLICT)
    if int(current["version"]) != data["expected_version"]:
        raise ControlledOperationError("ENTITY_VERSION_CONFLICT", "Wersja obiektu zmieniła się", status=CONFLICT)
    before = json.loads(current["payload_json"])
    after = {"amount": data["amount"]}
    new_version = data["expected_version"] + 1
    cursor = db.execute(
        """UPDATE internal_versioned_resources SET payload_json=?,version=?,updated_at=?
           WHERE resource_id=? AND version=?""",
        (json.dumps(after, ensure_ascii=False), new_version, _now(), data["resource_id"], data["expected_version"]),
    )
    if cursor.rowcount != 1:
        raise ControlledOperationError("ENTITY_VERSION_CONFLICT", "Wersja obiektu zmieniła się", status=CONFLICT)
    record_audit_event(
        "internal.versioned_resource.update", result=SUCCESS, actor_context=actor,
        entity_type="internal_versioned_resource", entity_id=data["resource_id"],
        correlation_id=correlation_id, before_state=before, after_state=after,
        entity_version_before=data["expected_version"], entity_version_after=new_version,
        transaction_connection=db,
    )
    return {"resource_id": data["resource_id"], "version": new_version, "amount": data["amount"]}


_HANDLERS: dict[str, Callable[[Mapping[str, Any], ActorContext, str, sqlite3.Connection | None], Any]] = {
    "orders.internal_note.add": _order_note_add,
    "orders.status.transition": _order_transition,
    "agent.terminology.search": agent_conversation.search_terminology,
    "agent.terminology.remember": agent_conversation.remember_terminology,
    "agent.memory.search": agent_conversation.search_memory,
    "agent.memory.remember": agent_conversation.remember_memory,
    "business.describe_schema": business_query.describe_schema,
    "business.query": business_query.query,
    "business.orders.state": lambda data, actor, correlation_id, transaction_connection=None:
        business_read_models.orders_state(
            data, actor, correlation_id, transaction_connection,
            connection_factory=_factory(),
        ),
    "business.daily.state": lambda data, actor, correlation_id, transaction_connection=None:
        business_read_models.daily_state(
            data, actor, correlation_id, transaction_connection,
            connection_factory=_factory(),
        ),
    "dashboard.read": lambda data, actor, correlation_id, transaction_connection=None:
        dashboard_read.build_dashboard_read(
            _factory(), current_time=_business_now(),
            overdue_invoice_rows=lambda db: cash_flow_overdue_invoices(
                db, current_time=_business_now()),
            build_replenishment_analysis=build_replenishment_analysis,
            recommended_replenishments=recommended_replenishments,
            calculate_fulfillment_readiness=calculate_fulfillment_readiness,
            include_items=bool(data.get('include_items', True)),
        ),
    "business.inventory.state": lambda data, actor, correlation_id, transaction_connection=None:
        business_read_models.inventory_state(
            data, actor, correlation_id, transaction_connection,
            connection_factory=_factory(),
        ),
    "business.finance.state": lambda data, actor, correlation_id, transaction_connection=None:
        business_read_models.finance_state(
            data, actor, correlation_id, transaction_connection,
            invoice_search=lambda query: _invoices_search(
                query, actor, correlation_id, transaction_connection),
            invoice_overdue=lambda query: _invoices_overdue(
                query, actor, correlation_id, transaction_connection),
            sales_summary=lambda query: _sales_summary(
                query, actor, correlation_id, transaction_connection),
        ),
    "business.deliveries.state": lambda data, actor, correlation_id, transaction_connection=None:
        business_read_models.deliveries_state(
            data, actor, correlation_id, transaction_connection,
            connection_factory=_factory(),
        ),
    "inventory.product.search": _product_search,
    "inventory.product.get": _product_get,
    "inventory.summary": _inventory_summary,
    "inventory.replenishment.ranking": _replenishment_ranking,
    "inventory.count.get_expected": _inventory_count_expected,
    "inventory.count.session.start": _inventory_count_session_start,
    "inventory.count.summary": _inventory_count_summary,
    "inventory.count.record": _inventory_count_record,
    "inventory.count.complete": _inventory_count_complete,
    "inventory.count.history": _inventory_count_history,
    "inventory.count.keep_result": _inventory_count_keep_result,
    "inventory.count.pause": lambda data,actor,correlation_id,transaction_connection=None: _inventory_count_activity(data,actor,correlation_id,transaction_connection,action='pause'),
    "inventory.count.resume": lambda data,actor,correlation_id,transaction_connection=None: _inventory_count_activity(data,actor,correlation_id,transaction_connection,action='resume'),
    "inventory.adjust": _inventory_adjust,
    "orders.search": _orders_search,
    "orders.get": _orders_get,
    "orders.summary": _orders_summary,
    "orders.fulfillment.readiness": _orders_fulfillment_readiness,
    "orders.customer_shipping_options": _orders_customer_shipping_options,
    packing_history.OPERATION: lambda data, actor, correlation_id, transaction_connection=None:
        _packing_history_read(data),
    shipment_read.OPERATION: _shipment_read,
    payment_reminders.READ: payment_reminders.read,
    payment_reminders.WRITE: lambda *_args, **_kwargs: None,
    search_analytics.OPERATION: search_analytics.business_read,
    CASHFLOW_READ_OPERATION: cashflow_business_read,
    "orders.packing.check": _orders_packing_check,
    "orders.packing.shortage.report": _packing_shortage_report,
    "orders.packing.confirm": _packing_confirm,
    "invoices.search": _invoices_search,
    "invoices.get": _invoices_get,
    "invoices.overdue": _invoices_overdue,
    "customers.search": _customers_search,
    "customers.get": _customers_get,
    "china.orders.summary": _china_orders_summary,
    "china.orders.search": _china_orders_search,
    "china.orders.get": _china_orders_get,
    "business.sales.summary": _sales_summary,
    "internal.test.change_setting": _pilot_change,
    # External operations are queued below and are never called through this map.
    "internal.test.external.execute": lambda *_args, **_kwargs: None,
}


def _execute_local_approved(
    execution_id, definition, actor, data, stored_approval, entity_type, entity_id, expected_version, correlation_id
):
    """Consume approval, mutate pilot and record success in one SQLite transaction."""
    db = _factory()()
    try:
        if definition.operation_name.startswith('inventory.count.') or definition.operation_name == 'inventory.adjust':
            import remanent_remote
            remanent_remote.ensure_ready(db)
        db.execute("BEGIN IMMEDIATE")
        if definition.operation_name in LOCAL_WRITES:
            binding = db.execute('SELECT human_id FROM internal_business_write_actors WHERE execution_id=?',
                                 (execution_id,)).fetchone()
            if not binding and definition.operation_name in ORDER_WRITES:
                binding = db.execute('SELECT human_id FROM internal_order_write_actors WHERE execution_id=?',
                                     (execution_id,)).fetchone()
            if binding:
                human = load_actor_context(binding['human_id'])
                if human is None or any(human.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
                    raise ControlledOperationError('PERMISSION_DENIED', 'Inicjator utracił permission', status=DENIED)
            current_version = _validate_local_write(db, data, actor, definition)
        else:
            current = db.execute(
                "SELECT version FROM internal_versioned_resources WHERE resource_id=?", (entity_id,)
            ).fetchone()
            current_version = int(current["version"]) if current else None
        if stored_approval:
            approvals.authorize_execution(
                stored_approval, actor, definition.operation_name, payload=data,
                entity_type=entity_type, entity_id=entity_id,
                operation_version=definition.operation_version,
                expected_entity_version=expected_version,
                current_entity_version=current_version,
                transaction_connection=db,
            )
        output = validate_output(
            definition,
            _HANDLERS[definition.operation_name](data, actor, correlation_id, db),
        )
        now = _now()
        db.execute(
            """UPDATE internal_operation_executions
               SET status='SUCCESS',completed_at=?,updated_at=?,result_summary=?
               WHERE execution_id=? AND status='RUNNING'""",
            (now, now, json.dumps(sanitize_audit_data(output), ensure_ascii=False, separators=(",", ":")), execution_id),
        )
        row = db.execute(
            "SELECT * FROM internal_operation_executions WHERE execution_id=?", (execution_id,)
        ).fetchone()
        _audit("business_operation.success", definition, actor, row, SUCCESS, transaction_connection=db)
        result = _result_from_row(row)
        db.commit()
        if _write_success_observer and definition.operation_name in LOCAL_WRITES:
            try:
                _write_success_observer(definition.operation_name, output)
            except Exception as exc:
                logger.error(
                    "BUSINESS_OPERATION_POST_WRITE_CONSISTENCY %s",
                    json.dumps({
                        "operation": definition.operation_name,
                        "status": "FAILED",
                        "exception_type": type(exc).__name__,
                    }, sort_keys=True),
                )
        return result
    except approvals.StaleApproval as exc:
        db.rollback()
        row = _transition(execution_id, definition, actor, "CONFLICT", "business_operation.conflict", CONFLICT,
                          error_code=exc.code, message=str(exc), completed=True)
        return _result_from_row(row)
    except approvals.ApprovalDenied as exc:
        db.rollback()
        row = _transition(execution_id, definition, actor, "DENIED", "business_operation.denied", DENIED,
                          error_code=exc.code, message=str(exc), completed=True)
        return _result_from_row(row)
    except ControlledOperationError as exc:
        db.rollback()
        terminal = exc.status if exc.status in TERMINAL_STATUSES else FAILED
        event = 'business_operation.' + terminal.lower()
        result = terminal
        row = _transition(execution_id, definition, actor, terminal, event, result,
                          error_code=exc.error_code, message=exc.safe_message, completed=True)
        return _result_from_row(row)
    except Exception as exc:
        db.rollback()
        logger.error('BUSINESS_OPERATION_HANDLER_FAILED %s', json.dumps({
            'operation': definition.operation_name, 'execution_id': execution_id,
            'correlation_id': correlation_id, 'exception_type': type(exc).__name__,
        }, sort_keys=True))
        row = _transition(execution_id, definition, actor, "FAILED", "business_operation.failed", FAILED,
                          error_code="HANDLER_FAILED", message='Nie udało się zakończyć operacji. Sprawdź jej wynik przed ponowieniem.', completed=True)
        return _result_from_row(row)
    finally:
        db.close()


def _safe_denial(operation: str, version: int, execution_id: str, actor, correlation, code: str, message: str, *, status=DENIED):
    return OperationResult(
        status=status, data=None, operation=operation, operation_version=version,
        execution_id=execution_id, request_id=getattr(actor, "request_id", "") or str(uuid.uuid4()),
        correlation_id=correlation, error_code=code,
        safe_error_message=sanitize_audit_text(message),
    )


def _safe_diagnostic_args(data: Mapping[str, Any]) -> dict[str, Any]:
    safe = {"keys": sorted(str(key) for key in data)}
    if "query" in data:
        safe["query_length"] = len(str(data.get("query") or ""))
    for key in ("status", "payment_status", "period", "date_field", "as_of", "scope", "limit"):
        if key in data:
            safe[key] = data[key]
    return safe


def _diagnostic_result(operation: str, *, status: str, started: float,
                       output: Any = None, error_code: str = "", stage: str = "complete",
                       freshness: Mapping[str, Any] | None = None) -> None:
    count = None
    if isinstance(output, Mapping):
        count = output.get("count", output.get("order_count", output.get("product_count")))
    payload_size = len(json.dumps(sanitize_audit_data(output), ensure_ascii=False, separators=(",", ":")).encode("utf-8")) if output is not None else 0
    payload = {
        "operation": operation, "status": status, "count": count,
        "error_code": error_code, "payload_size": payload_size, "stage": stage,
        "operation_ms": round((time.perf_counter() - started) * 1000, 2),
    }
    if freshness:
        payload.update({key: freshness[key] for key in (
            "freshness_group", "freshness_check_ms", "sync_ms", "cache_hit", "snapshot_age_seconds",
        ) if key in freshness})
    logger.info("BUSINESS_OPERATION_RESULT %s", json.dumps(payload, ensure_ascii=False, sort_keys=True))


def execute_business_operation(
    actor_context: ActorContext,
    operation_name: str,
    input_data: Mapping[str, Any],
    *,
    idempotency_key: str = "",
    approval_id: str = "",
    correlation_id: str = "",
    claimed_permission: str = "",
    claimed_risk_level: str = "",
    claimed_actor_type: str = "",
) -> OperationResult:
    """Execute one explicitly registered operation through the central gate."""
    del claimed_permission, claimed_risk_level, claimed_actor_type
    execution_id = str(uuid.uuid4())
    correlation = current_correlation_id(correlation_id)
    definition = OPERATION_REGISTRY.get(str(operation_name))
    if definition is None:
        return _safe_denial(str(operation_name), 0, execution_id, actor_context, correlation, "UNKNOWN_OPERATION", "Operacja nie jest zarejestrowana")
    try:
        actor = _trusted_actor(actor_context)
        if not definition.enabled or _operation_feature_disabled(definition.operation_name):
            raise ControlledOperationError("OPERATION_DISABLED", "Operacja jest wyłączona", status=DENIED)
        if definition.operation_name not in _HANDLERS:
            raise ControlledOperationError("HANDLER_NOT_FOUND", "Brak bezpiecznego handlera", status=DENIED)
        data = validate_input(definition, input_data)
        if definition.operation_name in SUPERVISED_WRITES:
            if idempotency_key and idempotency_key != data['idempotency_key']:
                raise ControlledOperationError('IDEMPOTENCY_CONFLICT', 'Niezgodny klucz idempotency', status=CONFLICT)
            idempotency_key = data['idempotency_key']
        if actor.actor_type not in definition.actor_types_allowed:
            raise ControlledOperationError("ACTOR_TYPE_DENIED", "Ten typ aktora nie może wykonać operacji", status=DENIED)
        policy = approvals.get_policy(definition.operation_name, definition.operation_version)
        if policy.permission != definition.required_permission or policy.risk_level != definition.risk_level:
            raise ControlledOperationError("REGISTRY_POLICY_MISMATCH", "Registry i polityka są niespójne", status=DENIED)
        if any(actor.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
            raise ControlledOperationError("PERMISSION_DENIED", "Brak wymaganego permission", status=DENIED)
        if definition.idempotency_requirement == IDEMPOTENCY_REQUIRED and not SAFE_IDEMPOTENCY_KEY.fullmatch(idempotency_key or ""):
            raise ControlledOperationError("IDEMPOTENCY_KEY_REQUIRED", "Wymagany jest prawidłowy idempotency key", status=DENIED)
        if idempotency_key and not SAFE_IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise ControlledOperationError("INVALID_IDEMPOTENCY_KEY", "Nieprawidłowy idempotency key", status=DENIED)
        if definition.additional_required_permissions:
            _assert_operation_permission(actor, definition)
        effective_key = "" if definition.idempotency_requirement == IDEMPOTENCY_NONE else idempotency_key
        fingerprint = _fingerprint(definition, actor, data)
        entity_type, entity_id, expected_version = _entity(definition, data)
        existing = _idempotent_execution(definition, actor, effective_key)
        if existing is not None:
            if existing["input_fingerprint"] != fingerprint:
                return _safe_denial(definition.operation_name, definition.operation_version, existing["execution_id"], actor, existing["correlation_id"], "IDEMPOTENCY_CONFLICT", "Idempotency key został użyty dla innego inputu", status=CONFLICT)
            row = existing
        else:
            row = _create_execution(definition, actor, fingerprint, entity_type, entity_id, expected_version, effective_key, correlation)
        execution_id = row["execution_id"]
        if definition.operation_name in SUPERVISED_WRITES and row['input_fingerprint'] != fingerprint:
            return _safe_denial(definition.operation_name, definition.operation_version, execution_id,
                actor, row['correlation_id'], 'IDEMPOTENCY_CONFLICT',
                'Idempotency key został użyty dla innego inputu', status=CONFLICT)
        if row["status"] in TERMINAL_STATUSES:
            return _result_from_row(row)
        if definition.operation_name in LOCAL_WRITES and row['status'] == 'CREATED':
            db = _factory()()
            try:
                _validate_local_write(db, data, actor, definition)
            except ControlledOperationError as exc:
                terminal = exc.status if exc.status in TERMINAL_STATUSES else FAILED
                row = _transition(execution_id, definition, actor, terminal,
                    'business_operation.' + terminal.lower(), terminal,
                    error_code=exc.error_code, message=exc.safe_message, completed=True,
                    expected_statuses=('CREATED',))
                return _result_from_row(row or _execution(execution_id))
            finally:
                db.close()
        if definition.operation_name in invoice_amendment.WRITES and row['status'] == 'CREATED':
            invoice_amendment.validate(data)
        if definition.operation_name in fulfillment_operations.WRITES and row['status'] == 'CREATED':
            try:
                fulfillment_operations.preflight(definition.operation_name, data, actor)
            except ControlledOperationError as exc:
                row = _transition(execution_id, definition, actor, exc.status, 'business_operation.' + exc.status.lower(), exc.status,
                                  error_code=exc.error_code, message=exc.safe_message, completed=True, expected_statuses=('CREATED',))
                return _result_from_row(row)
        evaluation = approvals.evaluate_operation(actor, definition.operation_name, operation_version=definition.operation_version)
        if not evaluation.allowed:
            row = _transition(execution_id, definition, actor, "DENIED", "business_operation.denied", DENIED,
                              error_code="PERMISSION_DENIED", message="Brak wymaganego permission", completed=True)
            return _result_from_row(row)
        if evaluation.requires_approval:
            stored_approval = row["approval_id"] or ""
            if not stored_approval:
                created_approval = approvals.request_approval(
                    actor, definition.operation_name, payload=data,
                    entity_type=entity_type, entity_id=entity_id,
                    operation_version=definition.operation_version,
                    expected_entity_version=expected_version,
                    correlation_id=row["correlation_id"], reason="Business Operation wymaga zgody",
                )
                if definition.operation_name in SUPERVISED_WRITES:
                    db = _factory()()
                    try:
                        db.execute('INSERT OR IGNORE INTO internal_business_write_actors(execution_id,human_id) VALUES(?,?)',
                                   (execution_id, actor.delegated_by_actor_id or actor.actor_id))
                        db.commit()
                    finally:
                        db.close()
                row = _transition(
                    execution_id, definition, actor, "PENDING_APPROVAL",
                    "business_operation.pending_approval", PENDING_APPROVAL,
                    approval_id=created_approval, expected_statuses=("CREATED",),
                )
                return _result_from_row(row or _execution(execution_id))
            if approval_id and approval_id != stored_approval:
                return _safe_denial(definition.operation_name, definition.operation_version, execution_id, actor, row["correlation_id"], "APPROVAL_MISMATCH", "Approval nie należy do execution")
            snapshot = approvals.get_request_snapshot(stored_approval)
            if snapshot is None or snapshot["status"] == "PENDING":
                return _result_from_row(row)
            if snapshot["status"] != "APPROVED":
                row = _transition(execution_id, definition, actor, "DENIED", "business_operation.denied", DENIED,
                                  error_code="APPROVAL_NOT_APPROVED", message=f"Approval ma status {snapshot['status']}", completed=True)
                return _result_from_row(row)
            if definition.operation_name == "internal.test.external.execute":
                from external_execution import queue_execution
                queued = queue_execution(execution_id, actor, data, external_system="test")
                return _result_from_row(_execution(execution_id))
            if definition.operation_name == 'inventory.adjust':
                # Refresh before the existing atomic version and approval checks.
                fresh = execute_business_operation(actor, 'inventory.count.get_expected',
                    {'product_id':data['product_id']}, correlation_id=correlation)
                if fresh.status != SUCCESS:
                    raise ControlledOperationError(fresh.error_code, fresh.safe_error_message, status=fresh.status)
            claimed = _transition(
                execution_id, definition, actor, "RUNNING", "business_operation.started", SUCCESS,
                started=True, expected_statuses=("PENDING_APPROVAL",),
            )
            if claimed is None:
                current = _execution(execution_id)
                if current["status"] == "RUNNING" and definition.operation_name in LOCAL_WRITES:
                    current = _wait_for_idempotent_result(execution_id)
                return _result_from_row(current, status=NOOP if current["status"] == "RUNNING" else None)
            if definition.operation_name in SERVICE_WRITES:
                if definition.operation_name in fulfillment_operations.WRITES:
                    executor = fulfillment_operations.execute
                elif definition.operation_name in invoice_amendment.WRITES:
                    executor = invoice_amendment.execute
                else:
                    executor = payment_reminders.execute
                return executor(execution_id, definition, actor, data, stored_approval,
                    entity_type, entity_id, expected_version, row['correlation_id'])
            if definition.operation_name not in LOCAL_WRITES | {"internal.test.change_setting"}:
                row = _transition(
                    execution_id, definition, actor, "DENIED", "business_operation.denied", DENIED,
                    error_code="EXECUTION_MODE_NOT_IMPLEMENTED",
                    message="Brak bezpiecznej semantyki wykonania dla tej operacji", completed=True,
                )
                return _result_from_row(row)
            return _execute_local_approved(
                execution_id, definition, actor, data, stored_approval,
                entity_type, entity_id, expected_version, row["correlation_id"],
            )
        else:
            claimed = _transition(execution_id, definition, actor, "RUNNING", "", SUCCESS,
                                  started=True, expected_statuses=("CREATED",))
            if claimed is None:
                return _result_from_row(_execution(execution_id), status=NOOP)
        if definition.operation_name in LOCAL_WRITES:
            return _execute_local_approved(execution_id, definition, actor, data, '',
                entity_type, entity_id, expected_version, row['correlation_id'])
        if definition.operation_name in fulfillment_operations.WRITES:
            return fulfillment_operations.execute(execution_id, definition, actor, data, '',
                entity_type, entity_id, expected_version, row['correlation_id'])
        handler_started = time.perf_counter()
        freshness: Mapping[str, Any] = {}
        logger.info("BUSINESS_OPERATION_INPUT %s", json.dumps({
            "operation": definition.operation_name, "correlation_id": row["correlation_id"],
            "request_id": actor.request_id, "args": _safe_diagnostic_args(data),
        }, ensure_ascii=False, sort_keys=True))
        try:
            if (_freshness_provider and definition.operation_name in FRESHNESS_GROUP_BY_OPERATION
                    and not (definition.operation_name == 'inventory.count.get_expected' and _voice_inventory_refresh)):
                parameter_count = len(inspect.signature(_freshness_provider).parameters)
                freshness = (_freshness_provider(definition.operation_name, data)
                             if parameter_count >= 2 else _freshness_provider(definition.operation_name)) or {}
            raw_output = _HANDLERS[definition.operation_name](data, actor, row["correlation_id"], None)
            try:
                output = validate_output(definition, raw_output)
            except Exception:
                _diagnostic_result(definition.operation_name, status=FAILED, started=handler_started,
                                   output=raw_output, error_code="INVALID_HANDLER_OUTPUT", stage="output_validation",
                                   freshness=freshness)
                raise
        except ControlledOperationError as exc:
            if exc.error_code != "INVALID_HANDLER_OUTPUT":
                _diagnostic_result(definition.operation_name, status=exc.status, started=handler_started,
                                   error_code=exc.error_code, stage="handler", freshness=freshness)
            if definition.operation_name in DIRECT_READ_RESULT_OPERATIONS and exc.status == DENIED:
                event, audit_result, terminal = "business_operation.denied", DENIED, DENIED
            else:
                event = "business_operation.conflict" if exc.status == CONFLICT else "business_operation.failed"
                audit_result = CONFLICT if exc.status == CONFLICT else FAILED
                terminal = "CONFLICT" if exc.status == CONFLICT else "FAILED"
            row = _transition(execution_id, definition, actor, terminal, event, audit_result,
                              error_code=exc.error_code, message=exc.safe_message, completed=True)
            return _result_from_row(row)
        except Exception as exc:
            _diagnostic_result(definition.operation_name, status=FAILED, started=handler_started,
                               error_code="HANDLER_FAILED", stage="handler", freshness=freshness)
            logger.error('BUSINESS_OPERATION_HANDLER_FAILED %s', json.dumps({
                'operation': definition.operation_name, 'execution_id': execution_id,
                'correlation_id': correlation_id, 'exception_type': type(exc).__name__,
            }, sort_keys=True))
            safe_message = 'Nie udało się zakończyć operacji. Sprawdź jej wynik przed ponowieniem.'
            row = _transition(execution_id, definition, actor, "FAILED", "business_operation.failed", FAILED,
                              error_code="HANDLER_FAILED", message=safe_message, completed=True)
            return _result_from_row(row)
        _diagnostic_result(definition.operation_name, status=SUCCESS, started=handler_started, output=output,
                           freshness=freshness)
        row = _transition(execution_id, definition, actor, "SUCCESS", "business_operation.success", SUCCESS,
                          data=output, completed=True, expected_statuses=("RUNNING",))
        result = _result_from_row(row)
        # The persisted execution summary is deliberately audit-sanitized and depth-bounded.
        # Return the already validated canonical result for this request without weakening audit storage.
        return replace(result, data=output) if definition.operation_name in DIRECT_READ_RESULT_OPERATIONS else result
    except ControlledOperationError as exc:
        if 'actor' in locals() and isinstance(actor, ActorContext):
            try:
                return _persist_gate_denial(definition, actor, input_data, correlation, exc)
            except Exception:
                pass
        return _safe_denial(definition.operation_name, definition.operation_version, execution_id, actor_context, correlation, exc.error_code, exc.safe_message, status=exc.status)
    except Exception:
        return _safe_denial(definition.operation_name, definition.operation_version, execution_id, actor_context, correlation, "EXECUTION_GATE_FAILED", "Nie udało się bezpiecznie wykonać operacji", status=FAILED)


def operation_descriptor(definition: BusinessOperationDefinition) -> dict[str, Any]:
    descriptor = {
        "name": definition.operation_name,
        "version": definition.operation_version,
        "description": definition.description,
        "input_schema": definition.input_schema,
        "read_only": definition.read_only,
        "idempotency": definition.idempotency_requirement,
        "required_permissions": list(required_permissions(definition)),
    }
    contract = CAPABILITY_CONTRACTS.get(definition.operation_name)
    if contract is not None:
        descriptor["capability_contract"] = dict(contract)
    return descriptor


def list_available_operations(actor_context: ActorContext) -> list[dict[str, Any]]:
    actor = _trusted_actor(actor_context)
    visible = []
    for definition in OPERATION_REGISTRY.values():
        if (not definition.enabled
                or _operation_feature_disabled(definition.operation_name)
                or actor.actor_type not in definition.actor_types_allowed):
            continue
        if any(actor.permission_decision(permission) == PERMISSION_DENY for permission in required_permissions(definition)):
            continue
        try:
            policy = approvals.get_policy(definition.operation_name, definition.operation_version)
        except approvals.ApprovalDenied:
            continue
        if policy.permission != definition.required_permission or policy.risk_level != definition.risk_level:
            continue
        if definition.additional_required_permissions:
            try:
                _assert_operation_permission(actor, definition)
            except ControlledOperationError:
                continue
        visible.append(operation_descriptor(definition))
    return sorted(visible, key=lambda item: item["name"])


invoice_amendment.install(__import__(__name__))
fulfillment_operations.install(__import__(__name__))
invoice_payment_operations.install(__import__(__name__))
import human_approval
human_approval.install(__import__(__name__))
