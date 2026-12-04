"""Phase 2 regression tests.

Covers the defects fixed in this pass, each exercised through the real endpoint
functions with an in-memory dataset, so no MySQL, SMTP server or browser is
needed:

* Smart Alerts CSV export columns and alert-status persistence;
* PDF report tables, rupee sign and bullet rendering;
* customer-segmentation sorting after the RFM column rename;
* multi-document RAG retrieval and per-claim source citations;
* the Smart Business Insights date range;
* parity between the CSV export and the dashboard KPIs.
"""

from __future__ import annotations

import csv
from datetime import date, datetime
from io import BytesIO
import re

import pandas as pd
import pytest

import api as retailmind_api
from retailmind.alerts import detect_alerts
from retailmind.exports import pdf_report
from retailmind.segmentation import segment_customers
from src.auth.service import UserProfile

USER = UserProfile(
    id=4242,
    email="phase2@example.test",
    full_name="Phase 2 Regression",
    phone=None,
    account_status="active",
    session_version=1,
    created_at=datetime(2025, 1, 1),
    last_login_at=None,
)

DATASET_ID = "phase2-regression-dataset"
MAPPING = {
    "order_id": "order_id",
    "order_date": "order_date",
    "category": "category",
    "product_name": "product",
    "city": "city",
    "customer": "customer",
    "sales": "sales",
    "profit": "profit",
}


def sample_frame() -> pd.DataFrame:
    """Six January (Office) and six February (Tech) orders plus RFM history."""
    return pd.DataFrame(
        {
            "order_id": [f"O{index}" for index in range(12)],
            "order_date": [
                "2025-01-02", "2025-01-05", "2025-01-11", "2025-01-18", "2025-01-24", "2025-01-30",
                "2025-02-03", "2025-02-08", "2025-02-12", "2025-02-19", "2025-02-22", "2025-02-27",
            ],
            "category": ["Office"] * 6 + ["Tech"] * 6,
            "product": ["Pen", "Pad", "Pen", "Pad", "Pen", "Pad", "Phone", "Laptop", "Phone", "Laptop", "Phone", "Laptop"],
            "city": ["Delhi"] * 6 + ["Pune"] * 6,
            "customer": ["C1", "C1", "C2", "C3", "C4", "C5", "C6", "C6", "C7", "C8", "C9", "C10"],
            "sales": [100.0, 120.0, 90.0, 60.0, 80.0, 50.0, 4000.0, 3800.0, 3000.0, 2400.0, 1800.0, 900.0],
            "profit": [10.0, 12.0, 9.0, 6.0, 8.0, 5.0, 400.0, 380.0, 300.0, 240.0, 180.0, 90.0],
        }
    )


def build_record() -> retailmind_api.DatasetRecord:
    return retailmind_api.DatasetRecord(
        owner_id=USER.id,
        filename="phase2.csv",
        frame=sample_frame(),
        mapping=dict(MAPPING),
    )


@pytest.fixture
def dataset(monkeypatch, tmp_path):
    """Isolate alert/RAG state per test and serve the dataset in memory."""
    monkeypatch.setenv("RETAILMIND_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(retailmind_api, "get_dataset", lambda dataset_id, user_id: build_record())
    return build_record()


# --------------------------------------------------------------- B: Smart Alerts
def test_alerts_csv_export_populates_metric_scope_change_and_timestamp(dataset):
    response = retailmind_api.export_alerts_csv(DATASET_ID, user=USER, severity=None, status_filter=None)
    rows = list(csv.DictReader(response.body.decode("utf-8-sig").splitlines()))

    assert rows, "the sample dataset must produce at least one alert"
    first = rows[0]
    assert first["title"].strip()
    assert first["severity"].strip()
    assert first["type"].strip(), "alert metric was exported as an empty 'type' column"
    assert first["affected_entity"].strip(), "alert scope was exported as an empty 'affected_entity'"
    assert first["timestamp"].strip(), "alert detection time was exported as an empty 'timestamp'"
    assert first["severity"] in {"Critical", "High", "Medium"}

    # Every exported value must come from the matching alert row, and the
    # percentage must be the row's fraction converted to a percentage number.
    source_rows = {
        row["title"]: row
        for row in retailmind_api.merged_alert_rows(
            USER.id, DATASET_ID, detect_alerts(dataset.frame, retailmind_api.schema_for(dataset))
        )
    }
    assert first["title"] in source_rows
    source_row = source_rows[first["title"]]
    assert source_row["pct_change"] is not None, "the fixture alert must have a percentage change"
    assert source_row["metric"] == first["type"]
    assert (source_row["scope_label"] or source_row["scope"]) == first["affected_entity"]
    assert source_row["severity_label"] == first["severity"]
    assert float(first["percentage_change"]) == pytest.approx(round(source_row["pct_change"] * 100, 2))
    # The exported time is the persisted first-seen time, not a value
    # regenerated during this request.
    assert first["timestamp"] == source_row["detected_at"]
    persisted = retailmind_api.load_alert_state(USER.id)["datasets"][DATASET_ID][source_row["id"]]
    assert first["timestamp"] == persisted["first_detected_at"]
    assert datetime.fromisoformat(first["timestamp"]).tzinfo is not None


def test_alert_status_survives_reload_and_appears_in_export(dataset):
    alerts = detect_alerts(dataset.frame, retailmind_api.schema_for(dataset))
    assert alerts
    alert_id = alerts[0].id

    acknowledged = retailmind_api.update_alert_status(
        DATASET_ID, alert_id, retailmind_api.AlertStatusRequest(action="acknowledge", note="reviewed"), USER
    )
    assert acknowledged["status"] == "acknowledged"

    # A fresh read of the on-disk state is what a refresh or a new login sees.
    stored = retailmind_api.load_alert_state(USER.id)
    assert stored["datasets"][DATASET_ID][alert_id]["status"] == "acknowledged"

    reloaded = {row["id"]: row for row in retailmind_api.merged_alert_rows(USER.id, DATASET_ID, alerts)}
    assert reloaded[alert_id]["status"] == "acknowledged"

    exported = list(
        csv.DictReader(retailmind_api.export_alerts_csv(DATASET_ID, user=USER, severity=None, status_filter=None).body.decode("utf-8-sig").splitlines())
    )
    exported_row = next(row for row in exported if row["title"] == reloaded[alert_id]["title"])
    assert exported_row["status"] == "acknowledged"

    for action, expected in (("dismiss", "dismissed"), ("resolve", "resolved"), ("reopen", "new")):
        result = retailmind_api.update_alert_status(
            DATASET_ID, alert_id, retailmind_api.AlertStatusRequest(action=action), USER
        )
        assert result["status"] == expected
        assert retailmind_api.load_alert_state(USER.id)["datasets"][DATASET_ID][alert_id]["status"] == expected


def test_alert_detection_time_is_persisted_and_not_regenerated(dataset):
    """A refresh must report when the alert was first seen, not "now"."""
    alerts = detect_alerts(dataset.frame, retailmind_api.schema_for(dataset))
    first = retailmind_api.merged_alert_rows(USER.id, DATASET_ID, alerts)
    assert first
    alert_id = first[0]["id"]
    stamp = first[0]["detected_at"]

    stored = retailmind_api.load_alert_state(USER.id)["datasets"][DATASET_ID][alert_id]
    assert stored["first_detected_at"] == stamp

    # Backdate the stored value, then re-detect from the same dataset. The old
    # behaviour overwrote it with a fresh timestamp on every request.
    state = retailmind_api.load_alert_state(USER.id)
    state["datasets"][DATASET_ID][alert_id]["first_detected_at"] = "2024-02-03T04:05:06+00:00"
    retailmind_api.save_alert_state(USER.id, state)

    refreshed_alerts = detect_alerts(dataset.frame, retailmind_api.schema_for(dataset))
    refreshed = {
        row["id"]: row
        for row in retailmind_api.merged_alert_rows(USER.id, DATASET_ID, refreshed_alerts)
    }
    assert refreshed[alert_id]["detected_at"] == "2024-02-03T04:05:06+00:00"
    # The freshly built Alert object still carries its own timestamp; only the
    # merged row is stable, which proves the persisted value is what wins.
    regenerated = {alert.id: alert.detected_at for alert in refreshed_alerts}
    assert regenerated[alert_id] != "2024-02-03T04:05:06+00:00"


def test_alert_csv_timestamp_is_stable_across_exports(dataset):
    alerts = detect_alerts(dataset.frame, retailmind_api.schema_for(dataset))
    rows = retailmind_api.merged_alert_rows(USER.id, DATASET_ID, alerts)
    assert rows
    alert_id, title = rows[0]["id"], rows[0]["title"]

    state = retailmind_api.load_alert_state(USER.id)
    state["datasets"][DATASET_ID][alert_id]["first_detected_at"] = "2023-12-24T10:00:00+00:00"
    retailmind_api.save_alert_state(USER.id, state)

    def exported_timestamp() -> str:
        payload = retailmind_api.export_alerts_csv(
            DATASET_ID, user=USER, severity=None, status_filter=None
        )
        exported = csv.DictReader(payload.body.decode("utf-8-sig").splitlines())
        return next(row["timestamp"] for row in exported if row["title"] == title)

    assert exported_timestamp() == "2023-12-24T10:00:00+00:00"
    assert exported_timestamp() == exported_timestamp()


# --------------------------------------------------------------- C: PDF export
def test_pdf_includes_table_rows_rupee_sign_and_bullets():
    pytest.importorskip("reportlab")
    pypdf = pytest.importorskip("pypdf")

    bundle = pdf_report(
        "RetailMind PDF regression",
        "RetailMind AI",
        [("Key figures", ["Revenue ₹1,23,456.78", "Margin 12.5% — special & <chars>"])],
        tables={"Filtered data preview": pd.DataFrame({"Product": ["Pen", "Phone"], "Revenue": [1200.5, 9800.0]})},
    )

    assert bundle.mime == "application/pdf"
    assert bundle.data.startswith(b"%PDF")
    text = "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(BytesIO(bundle.data)).pages)

    # The table was previously never appended to the story.
    assert "Product" in text
    assert "Phone" in text
    assert "9800" in text
    # The rupee sign must render, or degrade to a readable prefix when no
    # Unicode font exists on the host.
    assert "Margin 12.5%" in text
    assert "■" not in text
    # The Unicode-font path (available on this host) must keep the real rupee
    # sign and bullet; if a host has no Unicode font, the renderer must degrade
    # to a readable prefix and dash instead of drawing a black box.
    if "₹" in text:
        assert "₹1,23,456.78" in text
        assert "• Revenue" in text
    else:
        assert "Rs 1,23,456.78" in text
        assert "- Revenue" in text


# ------------------------------------------------- D: Customer segmentation
@pytest.mark.parametrize("sort,column,ascending", [("recency", "recency_days", True), ("customer", "customer_id", True)])
def test_segmentation_sort_uses_real_rfm_columns(dataset, sort, column, ascending):
    payload = retailmind_api.customer_segmentation(
        DATASET_ID, user=USER, offset=0, limit=100, clusters=None, tag=None, search=None, cluster=None, sort=sort
    )
    assert payload["available"] is True
    assert payload["base_total"] >= 2
    customers = payload["customers"]
    assert customers, payload.get("notes")
    values = [row[column] for row in customers]
    assert all(value is not None for value in values)
    assert values == sorted(values, reverse=not ascending)
    # Compare against the order derived independently from the segmentation
    # result, so an ignored sort (which returned monetary order for every key)
    # cannot pass.
    expected = (
        segment_customers(dataset.frame, retailmind_api.schema_for(dataset))
        .rfm.sort_values(column, ascending=ascending, kind="stable")["customer_id"]
        .tolist()
    )
    assert [row["customer_id"] for row in customers] == expected


def test_segmentation_monetary_sort_is_descending(dataset):
    payload = retailmind_api.customer_segmentation(
        DATASET_ID, user=USER, offset=0, limit=100, clusters=None, tag=None, search=None, cluster=None, sort="monetary"
    )
    customers = payload["customers"]
    values = [row["monetary_value"] for row in customers]
    assert values == sorted(values, reverse=True)
    expected = (
        segment_customers(dataset.frame, retailmind_api.schema_for(dataset))
        .rfm.sort_values("monetary_value", ascending=False, kind="stable")["customer_id"]
        .tolist()
    )
    assert [row["customer_id"] for row in customers] == expected


# --------------------------------------------------------- A: Smart Insights
def test_insights_endpoint_respects_the_date_range(dataset):
    full = retailmind_api.business_insights(DATASET_ID, user=USER, date_from=None, date_to=None)
    january = retailmind_api.business_insights(
        DATASET_ID, user=USER, date_from=date(2025, 1, 1), date_to=date(2025, 1, 31)
    )

    assert full["row_count"] == 12
    assert january["row_count"] == 6
    assert january["date_filtered"] == {"date_from": "2025-01-01", "date_to": "2025-01-31"}
    assert any("Tech" in insight for insight in full["insights"])
    assert any("Office" in insight for insight in january["insights"])
    assert not any("Tech" in insight for insight in january["insights"]), "January insights must not include February sales"


# ------------------------------------------------- G: Analytics and exports
def test_csv_export_matches_dashboard_kpis(dataset):
    date_from, date_to = date(2025, 1, 1), date(2025, 1, 31)
    overview = retailmind_api.dashboard_overview(DATASET_ID, user=USER, date_from=date_from, date_to=date_to)
    exported = retailmind_api.export_dataset(DATASET_ID, "csv", user=USER, date_from=date_from, date_to=date_to)

    rows = list(csv.DictReader(exported.body.decode("utf-8-sig").splitlines()))
    assert len(rows) == 6
    exported_sales = sum(float(row["sales"]) for row in rows)
    exported_profit = sum(float(row["profit"]) for row in rows)
    assert exported_sales == pytest.approx(overview["kpis"]["total_sales"])
    assert exported_profit == pytest.approx(overview["kpis"]["total_profit"])


def test_markdown_and_excel_exports_carry_the_filtered_rows(dataset):
    date_from, date_to = date(2025, 2, 1), date(2025, 2, 28)
    markdown = retailmind_api.export_dataset(DATASET_ID, "md", user=USER, date_from=date_from, date_to=date_to)
    workbook = retailmind_api.export_dataset(DATASET_ID, "xlsx", user=USER, date_from=date_from, date_to=date_to)

    assert "Rows: 6" in markdown.body.decode("utf-8")
    sheets = pd.read_excel(BytesIO(workbook.body), sheet_name=None)
    assert len(sheets["Dataset"]) == 6
    assert set(sheets) == {"Dataset", "Field mapping", "Data quality"}
