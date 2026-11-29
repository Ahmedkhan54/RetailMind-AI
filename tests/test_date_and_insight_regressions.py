"""Regression tests for the defects fixed in this verification pass.

Covers:

* Excel serial date columns (``45406``) reaching the dashboards as 1970 dates;
* the schema failing to classify a serial ``*date*`` column as a date, while
  calendar parts such as ``Year`` must stay measures;
* report date ranges silently dropping every serial-dated row;
* alert windows, RFM recency and chat period filters reading 1970 for serials;
* Smart Business Insights always claiming the previous period has no sales;
* a duplicate saved-report name surfacing as a misleading 503.
"""

from __future__ import annotations

from datetime import date
from datetime import datetime

import pandas as pd
import pytest

import api as retailmind_api
from analytics import prepare_data
from retailmind.ai.chat import _filter_period
from retailmind.ai.nlp import Period
from retailmind.alerts import detect_alerts
from retailmind.forecasting import forecast_series, prepare_series
from retailmind.schema import infer_schema
from retailmind.segmentation import segment_customers
from src.auth.service import AuthService, AuthenticationError, UserProfile

USER = UserProfile(
    id=5151,
    email="dates@example.test",
    full_name="Date Regression",
    phone=None,
    account_status="active",
    session_version=1,
    created_at=datetime(2025, 1, 1),
    last_login_at=None,
)

DATASET_ID = "serial-date-dataset"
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

# 45406 is 2024-04-24 in the Excel 1900 date system.
SERIAL_DATES = {
    "2024-11-03": 45599,
    "2024-11-18": 45614,
    "2024-12-01": 45627,
    "2024-12-17": 45643,
    "2024-12-23": 45649,
}


def serial_frame() -> pd.DataFrame:
    """Five orders whose dates arrive as Excel serial day numbers."""
    labels = list(SERIAL_DATES)
    return pd.DataFrame(
        {
            "order_id": [f"S{index}" for index in range(len(labels))],
            "order_date": [SERIAL_DATES[label] for label in labels],
            "category": ["Office"] * len(labels),
            "product": ["Pen", "Pad", "Pen", "Pad", "Pen"],
            "city": ["Delhi"] * len(labels),
            "customer": ["C1", "C2", "C3", "C4", "C5"],
            "sales": [100.0, 200.0, 300.0, 400.0, 500.0],
            "profit": [10.0, 20.0, 30.0, 40.0, 50.0],
        }
    )


def serial_history_frame() -> pd.DataFrame:
    """Ninety-two daily orders whose dates are Excel serials.

    Sales drop by 90% for the last 30 days, so period-over-period alerting has
    something real to detect once the serial dates are read correctly.
    """
    first_serial = 45444  # 2024-06-01
    rows = []
    for offset in range(92):
        sales = 100.0 if offset >= 62 else 1000.0
        rows.append(
            {
                "order_id": f"H{offset}",
                "order_date": first_serial + offset,
                "category": "Office",
                "product": "Pen",
                "city": "Delhi",
                "customer": f"C{offset % 7}",
                "sales": sales,
                "profit": sales * 0.1,
            }
        )
    return pd.DataFrame(rows)


def build_record() -> retailmind_api.DatasetRecord:
    return retailmind_api.DatasetRecord(
        owner_id=USER.id,
        filename="serial.xlsx",
        frame=serial_frame(),
        mapping=dict(MAPPING),
    )


@pytest.fixture
def dataset(monkeypatch, tmp_path):
    monkeypatch.setenv("RETAILMIND_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(retailmind_api, "get_dataset", lambda dataset_id, user_id: build_record())
    return build_record()


def test_prepare_data_reads_excel_serial_dates_as_real_days():
    prepared = prepare_data(serial_frame().rename(columns={"product": "product_name"}))

    assert prepared["order_date"].dt.year.unique().tolist() == [2024]
    assert prepared["order_date"].min().date() == date(2024, 11, 3)
    assert prepared["order_date"].max().date() == date(2024, 12, 23)


def test_schema_classifies_date_named_serial_column_as_a_date():
    schema = infer_schema(serial_frame())

    assert schema.dates == ["order_date"]
    assert schema.role_column("date") == "order_date"


def test_calendar_part_columns_are_not_mistaken_for_serial_dates():
    """``Year``/``Month`` are measures; they must not claim the date role."""
    frame = serial_frame().drop(columns=["customer"])
    frame["Year"] = [2024, 2024, 2023, 2023, 2022]
    frame["Month"] = [1, 2, 1, 2, 1]
    reordered = frame[["Year", "Month", *[column for column in frame.columns if column not in {"Year", "Month"}]]]

    schema = infer_schema(reordered)

    assert schema.dates == ["order_date"]
    assert schema.role_column("date") == "order_date"


def test_report_date_range_keeps_serial_dated_rows_inside_the_range():
    record = build_record()

    december, filters = retailmind_api.filter_export_frame(record, date(2024, 12, 1), date(2024, 12, 31))

    assert len(december) == 3
    assert filters
    assert "2024-12-01" in filters.values()


def test_serial_dates_reach_alert_detection_as_real_days():
    frame = serial_history_frame()
    record = retailmind_api.DatasetRecord(
        owner_id=USER.id,
        filename="serial-history.xlsx",
        frame=frame,
        mapping=dict(MAPPING),
    )

    alerts = detect_alerts(frame, retailmind_api.schema_for(record))

    # The reported bug returned no alerts at all (the window bounds were empty),
    # so a non-empty result is part of the assertion, not incidental.
    assert alerts, "serial-dated history must still produce period alerts"
    periods = [alert.comparison_period or "" for alert in alerts]
    assert any("2024" in period for period in periods)
    assert all("1970" not in period for period in periods)
    revenue = next(alert for alert in alerts if alert.metric == "revenue")
    assert revenue.current_value is not None and revenue.current_value < revenue.previous_value


def test_rfm_recency_is_measured_from_serial_dates():
    frame = serial_history_frame()
    record = retailmind_api.DatasetRecord(
        owner_id=USER.id, filename="serial-history.xlsx", frame=frame, mapping=dict(MAPPING)
    )

    result = segment_customers(frame, retailmind_api.schema_for(record))

    assert result.available
    assert not result.rfm.empty
    # 92 daily orders ending on 2024-08-31: recency must be days, not 1970 years.
    assert result.rfm["recency_days"].max() <= 92
    assert str(result.rfm["last_purchase"].max())[:4] == "2024"


def test_chat_insights_match_datetime_dates_for_serial_workbooks():
    """Serial dates must yield the same insights as equivalent real dates."""
    from retailmind.ai.insights import generate_insights

    serial = serial_history_frame()
    as_datetime = serial.assign(order_date=pd.to_datetime(serial["order_date"], unit="D", origin="1899-12-30"))
    serial_record = retailmind_api.DatasetRecord(
        owner_id=USER.id, filename="serial-history.xlsx", frame=serial, mapping=dict(MAPPING)
    )
    datetime_record = retailmind_api.DatasetRecord(
        owner_id=USER.id, filename="serial-history.xlsx", frame=as_datetime, mapping=dict(MAPPING)
    )

    serial_insights = generate_insights(serial, retailmind_api.schema_for(serial_record))
    datetime_insights = generate_insights(as_datetime, retailmind_api.schema_for(datetime_record))

    assert serial_insights, "the fixture should support insights"
    assert [(item.title, item.text) for item in serial_insights] == [
        (item.title, item.text) for item in datetime_insights
    ]


def test_chat_period_filter_keeps_serial_dated_rows():
    frame = serial_history_frame()
    record = retailmind_api.DatasetRecord(
        owner_id=USER.id, filename="serial-history.xlsx", frame=frame, mapping=dict(MAPPING)
    )
    schema = retailmind_api.schema_for(record)
    period = Period(
        "August 2024",
        pd.Timestamp("2024-08-01"),
        pd.Timestamp("2024-08-31"),
        pd.Timestamp("2024-07-01"),
        pd.Timestamp("2024-07-31"),
    )

    current = _filter_period(frame, schema, period.current())

    assert len(current) == 31  # August has 31 daily rows


def test_forecast_series_reads_serial_dates_as_monthly_observations():
    schema = infer_schema(serial_frame())

    series, notes = prepare_series(serial_frame(), schema, "sales", frequency="Monthly")

    assert notes == []
    # November and December are distinct months, not a single 1970 bucket.
    assert [stamp.strftime("%Y-%m") for stamp in series["ds"]] == ["2024-11", "2024-12"]


def test_forecast_short_history_note_uses_a_readable_frequency():
    short = pd.DataFrame({"ds": pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"]), "y": [1.0, 2.0, 3.0]})

    result = forecast_series(short, metric="sales", frequency="MS", periods=3)

    note = " ".join(result.notes)
    assert "3 monthly observations" in note
    assert "ms observations" not in note


def test_business_insights_compare_with_the_preceding_period(dataset):
    payload = retailmind_api.business_insights(
        DATASET_ID,
        user=USER,
        date_from=date(2024, 12, 1),
        date_to=date(2024, 12, 31),
    )

    joined = " ".join(payload["insights"])
    assert "Previous-period comparison is unavailable" not in joined
    assert "versus the immediately preceding equal-length period" in joined


class _DuplicateCursor:
    def execute(self, sql, params=None):
        if "INSERT INTO saved_reports" in sql:
            error = Exception("Duplicate entry 'demo' for key 'uq_saved_reports_user_name'")
            error.errno = 1062
            raise error

    def close(self):
        pass


class _DuplicateConnection:
    def cursor(self, **_kwargs):
        return _DuplicateCursor()

    def rollback(self):
        pass

    def commit(self):
        pass

    def close(self):
        pass


def test_duplicate_saved_report_name_reports_the_conflict():
    service = AuthService(lambda: _DuplicateConnection())

    with pytest.raises(AuthenticationError) as raised:
        service.save_report(USER.id, "Monthly review", "csv", "{}")

    message = str(raised.value)
    assert "already exists" in message
    assert "temporarily unavailable" not in message


class _ProfileCursor:
    """Mimics MySQL: an UPDATE that changes nothing reports rowcount 0."""

    def __init__(self, account_exists: bool):
        self.account_exists = account_exists
        self.rowcount = 0
        self._pending = []

    def execute(self, sql, params=None):
        if sql.startswith("SELECT id FROM users WHERE email"):
            self._pending = [None]
        elif sql.startswith("UPDATE users"):
            self.rowcount = 0
        elif sql.startswith("SELECT id FROM users WHERE id"):
            self._pending = [{"id": USER.id}] if self.account_exists else [None]
        elif sql.startswith("SELECT id, email"):
            self._pending = [
                {
                    "id": USER.id,
                    "email": USER.email,
                    "full_name": "Date Regression",
                    "phone": None,
                    "account_status": "active",
                    "session_version": 1,
                    "created_at": USER.created_at,
                    "last_login_at": None,
                }
            ]
        else:
            self._pending = []

    def fetchone(self):
        return self._pending.pop(0) if self._pending else None

    def close(self):
        pass


class _ProfileConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, **_kwargs):
        return self._cursor

    def rollback(self):
        pass

    def commit(self):
        pass

    def close(self):
        pass


def test_saving_an_unchanged_profile_is_not_reported_as_a_missing_account():
    connection = _ProfileConnection(_ProfileCursor(account_exists=True))
    service = AuthService(lambda: connection)

    profile = service.update_profile(USER.id, "Date Regression", USER.email, None)

    assert profile.id == USER.id


def test_updating_a_profile_without_an_active_account_still_fails():
    connection = _ProfileConnection(_ProfileCursor(account_exists=False))
    service = AuthService(lambda: connection)

    with pytest.raises(AuthenticationError) as raised:
        service.update_profile(USER.id, "Date Regression", USER.email, None)

    assert "Account is unavailable" in str(raised.value)
