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
from retailmind.ai.rag import (
    NO_ANSWER,
    Chunk,
    RAGStore,
    _select_with_document_coverage,
)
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


# ------------------------------------------------------------------- F: RAG
def test_rag_coverage_promotes_a_second_document_into_a_small_slot_count():
    ranked = [
        (0.90, Chunk("dominant.txt", 0, "dominant passage one")),
        (0.85, Chunk("dominant.txt", 1, "dominant passage two")),
        (0.62, Chunk("specific.md", 0, "the only passage from the second document")),
    ]

    selected = _select_with_document_coverage(ranked, 2)

    assert [chunk.doc_name for _score, chunk in selected] == ["dominant.txt", "specific.md"]
    assert selected == sorted(selected, key=lambda item: item[0], reverse=True)


def test_rag_coverage_does_not_promote_weak_unrelated_documents():
    ranked = [
        (0.90, Chunk("dominant.txt", 0, "dominant passage one")),
        (0.85, Chunk("dominant.txt", 1, "dominant passage two")),
        (0.10, Chunk("unrelated.md", 0, "barely related passage")),
    ]

    selected = _select_with_document_coverage(ranked, 2)

    assert [chunk.doc_name for _score, chunk in selected] == ["dominant.txt", "dominant.txt"]


def _parse_citations(text: str) -> list[tuple[str, int]]:
    """Pair each claim with the citation marker that follows it."""
    pairs = re.findall(r"(.*?)\[(\d+)\]", text, flags=re.S)
    return [(sentence.strip(), int(position)) for sentence, position in pairs if sentence.strip()]


def _sentence_is_in_cited_chunk(store: RAGStore, answer, sentence: str, position: int) -> bool:
    source = answer.sources[position - 1]
    chunk = next(
        (item for item in store.chunks if item.doc_name == source.doc_name and item.chunk_index == source.chunk_index),
        None,
    )
    return chunk is not None and sentence in chunk.text


def _policy_store() -> RAGStore:
    store = RAGStore()
    store.add_document(
        "refund_policy.txt",
        (
            "Refund policy\n\nCustomers may request a refund within 7 days of delivery when the product is unused "
            "and the original packaging is intact.\n\nRefunds are processed to the original payment method after "
            "inspection. Approved refunds are credited within 5 business days."
        ).encode("utf-8"),
    )
    return store


def _large_refund_store() -> RAGStore:
    store = RAGStore()
    policy = "\n\n".join(
        f"Refund policy section {index}. A refund may be requested for a defective item after inspection "
        f"and the refund policy desk reviews every refund request within 7 days."
        for index in range(1, 13)
    )
    store.add_document("refund_policy.txt", policy.encode("utf-8"))
    store.add_document(
        "gift_card_terms.md",
        (
            "Gift card terms\n\nGift cards are excluded from the refund policy: gift card balances cannot be "
            "refunded to cash, and gift card refunds are issued as store credit only."
        ).encode("utf-8"),
    )
    return store


def test_rag_retrieves_evidence_from_multiple_documents():
    store = _large_refund_store()
    answer = store.answer("What is the refund policy for gift cards and how long does a refund take?", top_k=4)

    documents = {source.doc_name for source in answer.sources}
    assert {"refund_policy.txt", "gift_card_terms.md"} <= documents, (
        "a long document must not crowd every other document out of the evidence set"
    )
    citations = _parse_citations(answer.text)
    assert citations, "the extractive answer must carry citation markers"
    for sentence, position in citations:
        assert 1 <= position <= len(answer.sources), f"citation [{position}] has no matching source"
        assert _sentence_is_in_cited_chunk(store, answer, sentence, position), (
            f"claim is not in the chunk it cites: {sentence!r} -> [{position}]"
        )
    # The 7-day rule must be cited from the policy document, not merely present
    # anywhere in the payload.
    assert any(
        "7 days" in sentence and answer.sources[position - 1].doc_name == "refund_policy.txt"
        for sentence, position in citations
    ), "the 7-day refund rule must be cited from refund_policy.txt"


def test_rag_extractive_answer_cites_its_sources():
    store = _policy_store()
    answer = store.answer("How many days do customers have to request a refund?")

    assert answer.used_llm is False
    assert answer.sources
    citations = _parse_citations(answer.text)
    assert citations, "the answer must mark each claim with a citation"
    assert all(_sentence_is_in_cited_chunk(store, answer, sentence, position) for sentence, position in citations)
    # The claim must name the documented period, and the citation must point at
    # the source that actually contains that sentence for the user to check.
    window_claim = next((sentence for sentence, _ in citations if "7 days" in sentence), None)
    assert window_claim is not None
    assert window_claim in answer.sources[0].excerpt, "the visible excerpt must contain the cited claim"


@pytest.mark.parametrize(
    "question",
    [
        "What is the capital of France?",
        "What is the CEO phone number?",
        "What is the price match guarantee?",
        "What is the annual leave policy for employees?",
    ],
)
def test_rag_refuses_questions_the_documents_do_not_support(question):
    store = _policy_store()
    answer = store.answer(question)

    assert answer.sources == [], "an unsupported question must not cite any passage"
    assert answer.used_llm is False
    assert NO_ANSWER in answer.text, "the refusal must use the explicit no-answer message"
    assert "7 days" not in answer.text, "an unrelated question must not receive the refund window"


def test_rag_refuses_when_the_evidence_is_missing_from_every_document():
    store = RAGStore()
    store.add_document(
        "shipping_policy.txt",
        b"Shipping policy. Standard delivery takes five business days inside the country.",
    )
    answer = store.answer("What is the refund window for damaged goods?")
    assert answer.sources == []
    assert NO_ANSWER in answer.text


def test_rag_rejects_unrelated_questions_without_sources():
    store = RAGStore()
    store.add_document("refund_policy.txt", b"Refund policy. Customers may request a refund within 7 days of delivery.")
    answer = store.answer("What is the capital of France?")
    assert answer.sources == []
    assert "not found" in answer.text.lower()


# ------------------------------------------- F2: partially supported questions
def test_rag_does_not_apply_domestic_terms_to_an_international_question():
    """The refund policy describes domestic orders only."""
    store = _policy_store()
    answer = store.answer("What is the refund policy for international orders in Brazil?")

    assert answer.partial is True
    assert answer.sources == [], "no passage may be offered as support for a case it never covers"
    assert NO_ANSWER in answer.text
    assert "international" in answer.text and "brazil" in answer.text, (
        "the unsupported scope must be named explicitly"
    )
    assert {"international", "brazil"} <= set(answer.unsupported_terms)
    assert "7 days" not in answer.text, "domestic terms must not be presented as the answer"
    assert "instantly" not in answer.text.lower()


@pytest.mark.parametrize(
    "question,missing",
    [
        ("Can I get a refund for a defective item?", "defective"),
        ("Does the refund policy cover clearance items?", "clearance"),
        ("Is the refund policy different for corporate accounts?", "corporate"),
    ],
)
def test_rag_names_an_unsupported_condition_or_exception(question, missing):
    store = _policy_store()
    answer = store.answer(question)

    assert answer.partial is True
    assert answer.sources == []
    assert NO_ANSWER in answer.text
    assert missing in answer.text


def test_rag_partial_answer_keeps_citations_for_the_supported_part():
    """An unlisted extra topic is disclosed, not silently dropped."""
    store = _policy_store()
    answer = store.answer("What is the refund window and what is the price match guarantee?")

    assert answer.partial is True
    assert answer.sources, "the supported part must still cite its evidence"
    assert {"price", "match", "guarantee"} <= set(answer.unsupported_terms)
    assert all(term in answer.text for term in ("price", "match", "guarantee"))
    assert answer.text.startswith("The uploaded documents do not cover:")
    assert "7 days" in answer.text

    body = answer.text.split("answered below. ", 1)[-1]
    citations = _parse_citations(body)
    assert citations
    for sentence, position in citations:
        assert 1 <= position <= len(answer.sources)
        assert _sentence_is_in_cited_chunk(store, answer, sentence, position)


def test_rag_documents_that_do_cover_the_qualifier_are_not_flagged_as_partial():
    """The same qualifier is answerable when a document actually addresses it."""
    store = _large_refund_store()
    answer = store.answer("Are gift cards excluded from the refund policy?")

    assert answer.partial is False
    assert "gift_card_terms.md" in {source.doc_name for source in answer.sources}


# ------------------------------------------------ F3: visible source excerpts
def test_rag_excerpt_shows_a_citation_beyond_the_first_320_characters():
    store = RAGStore()
    filler = " ".join(
        f"Section {index} describes warehouse shelving, forklift routes and pallet labelling."
        for index in range(1, 14)
    )
    document = (
        f"Warehouse reference\n\n{filler}\n\nRefund policy: customers may request a refund within "
        "9 days of delivery when the product is unused and the packaging is intact."
    )
    store.add_document(
        "warehouse_and_refunds.txt", document.encode("utf-8"), chunk_size=4000, chunk_overlap=0
    )
    assert document.index("9 days") > 320, "the fixture must place the policy past the old excerpt window"

    answer = store.answer("How many days do customers have to request a refund?")
    citations = _parse_citations(answer.text)
    assert citations
    claim = next(sentence for sentence, _position in citations if "9 days" in sentence)
    source = answer.sources[0]

    assert claim in source.excerpt, "the excerpt must contain the sentence the answer cites"
    assert "9 days" in source.excerpt


def test_rag_excerpt_never_cites_text_the_user_cannot_see():
    store = _large_refund_store()
    answer = store.answer("What is the refund policy for gift cards and how long does a refund take?")

    for sentence, position in _parse_citations(answer.text):
        assert sentence in answer.sources[position - 1].excerpt, (
            f"cited text is missing from its displayed excerpt: {sentence!r}"
        )


# ------------------------------------------------ F4: measured passage budget
def test_rag_passage_budget_is_configurable_and_clamped(monkeypatch):
    from retailmind.ai import rag as rag_module

    monkeypatch.setenv("RETAILMIND_RAG_TOP_K", "99")
    assert rag_module._default_top_k() == 8
    monkeypatch.setenv("RETAILMIND_RAG_TOP_K", "1")
    assert rag_module._default_top_k() == 2
    monkeypatch.setenv("RETAILMIND_RAG_TOP_K", "not-a-number")
    assert rag_module._default_top_k() == rag_module.DEFAULT_TOP_K


def test_rag_multi_document_coverage_survives_the_passage_budget():
    store = _large_refund_store()
    for budget in (3, 4, 6):
        answer = store.answer(
            "What is the refund policy for gift cards and how long does a refund take?",
            top_k=budget,
        )
        documents = {source.doc_name for source in answer.sources}
        assert {"refund_policy.txt", "gift_card_terms.md"} <= documents, budget
        assert len(answer.sources) <= budget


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
