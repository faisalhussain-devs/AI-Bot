"""Structured request accepted from the language model and local API."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Metric = Literal[
    "net_sales", "gross_sales", "sales_orders", "sales_discounts", "loyalty_redeemed",
    "sales_gst", "sales_billed", "pos_cash", "pos_upi", "pos_card", "pos_aggregator_or_credit",
    "settlement_order_value", "payout_expected", "payout_received", "payout_deductions",
    "commission", "commission_gst", "penalties", "ads", "tds", "payout_missing", "payout_short",
    "purchases_total", "purchases_taxable", "purchases_gst", "purchase_invoices", "vendor_paid",
    "vendor_outstanding", "vendor_overdue", "open_purchase_invoices",
    "catering_net", "catering_gst", "catering_billed", "catering_received", "catering_outstanding",
    "bank_credits", "bank_debits", "bank_net_flow",
    "petty_cash", "cash_variance", "upi_variance", "net_variance",
]
Dimension = Literal["outlet", "location", "channel", "vendor", "category", "aggregator", "client", "day", "month"]
Action = Literal["aggregate", "compare_payouts", "bank_balance", "pay_overdue_scenario", "clarify"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Period(ContractModel):
    start: date
    end: date

    @model_validator(mode="after")
    def check_order(self):
        if self.end < self.start:
            raise ValueError("The period end precedes its start")
        return self


class Query(ContractModel):
    action: Action
    metrics: list[Metric] = Field(default_factory=list, max_length=6)
    periods: list[Period] = Field(default_factory=list, max_length=2)
    group_by: list[Dimension] = Field(default_factory=list, max_length=2)
    sort_by: Metric | None = None
    ascending: bool = False
    limit: int | None = Field(default=None, ge=1, le=100)
    outlets: list[str] = Field(default_factory=list, max_length=10)
    locations: list[str] = Field(default_factory=list, max_length=10)
    channels: list[str] = Field(default_factory=list, max_length=5)
    vendors: list[str] = Field(default_factory=list, max_length=20)
    categories: list[str] = Field(default_factory=list, max_length=15)
    aggregators: list[str] = Field(default_factory=list, max_length=2)
    clients: list[str] = Field(default_factory=list, max_length=10)
    clarification: Literal["metric", "period", "entity", "unsupported", "combine"] | None = None

    @model_validator(mode="after")
    def check_shape(self):
        for key in ("metrics", "group_by"):
            values = getattr(self, key)
            if len(set(values)) != len(values):
                raise ValueError(f"Duplicate field in {key}")
        if any(not value.strip() for field in FILTERS for value in getattr(self, field)):
            raise ValueError("Filters cannot be blank")
        if self.action == "aggregate" and not self.metrics:
            raise ValueError("An aggregate needs at least one metric")
        if self.action == "clarify" and not self.clarification:
            raise ValueError("A clarification needs a question for the user")
        if self.action != "clarify" and self.clarification:
            raise ValueError("Only a clarification can include a question")
        if self.sort_by and self.sort_by not in self.metrics:
            raise ValueError("The sort field must be one of the requested metrics")
        return self


FILTERS = {
    "outlets": "outlet", "locations": "location", "channels": "channel",
    "vendors": "vendor", "categories": "category", "aggregators": "aggregator", "clients": "client",
}

ACTION_FIELDS = {
    "aggregate": {"metrics", "periods", "group_by", "sort_by", "ascending", "limit", *FILTERS},
    "compare_payouts": {"periods", "group_by", "outlets", "aggregators"},
    "bank_balance": {"periods"},
    "pay_overdue_scenario": set(),
    "clarify": {"clarification"},
}


def router_schema():
    return Query.model_json_schema()


def validate_router_output(text):
    import json
    raw = json.loads(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("action"), str) or raw["action"] not in ACTION_FIELDS:
        raise ValueError("Unknown routing action")
    defaults = {field: info.get_default(call_default_factory=True) for field, info in Query.model_fields.items()}
    if raw["action"] == "compare_payouts":
        for field in ("sort_by", "ascending", "limit"):
            raw.pop(field, None)
        comparison_metrics = {"net_sales", "settlement_order_value", "payout_deductions", "payout_expected",
                              "payout_received", "payout_missing", "payout_short"}
        if raw.get("metrics") and isinstance(raw["metrics"], list) and all(
            isinstance(metric, str) and metric in comparison_metrics for metric in raw["metrics"]
        ):
            raw.pop("metrics")
    if raw["action"] == "aggregate" and raw.get("clarification") == "metric" and raw.get("metrics"):
        raw.pop("clarification")
    for field in raw.keys() & defaults.keys() - ACTION_FIELDS[raw["action"]] - {"action"}:
        if raw[field] == defaults[field]:
            raw.pop(field)
    if raw.keys() - (ACTION_FIELDS[raw["action"]] | {"action"}):
        raise ValueError("Fields not permitted for this action")
    return Query.model_validate_json(json.dumps(raw), strict=True)
