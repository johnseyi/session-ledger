import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from sessionledger import db
from sessionledger.config import Config
from sessionledger.tools.fixture_publisher import Publisher

UTC = timezone.utc

# These tests replay a recorded broker price export. That export is not redistributed in this repository, so they are
# skipped (never silently passed) when it is absent. See README, "Tests".
RECORDED = Path(__file__).resolve().parents[2] / "replay/inputs/eurusd-m5-bars.csv"
NEEDS_RECORDED = {
    "test_20_nov_acceptance_case",
    "test_23_nov_expiry_open_versus_knowable",
    "test_a12_a27_spread_embedded_no_attribution",
    "test_a13_commission_unknown_everywhere",
    "test_a18_determinism_and_frozen_inputs_unchanged",
    "test_a20_worked_examples",
    "test_a26_a32_boundaries_on_every_record",
    "test_a29_a19_counts_sum_to_signals",
    "test_a30b_same_sets_show_band",
    "test_a5_a6_non_qualifying_and_reserve_not_simulated",
    "test_altered_attempt_file_is_refused",
    "test_bad_or_withheld_dates_are_refused",
    "test_cli_mismatched_closing_record_prevents_classification",
    "test_cli_missing_closing_record_prevents_classification",
    "test_cli_refuses_before_close_even_with_valid_record",
    "test_cli_valid_synthetic_closing_record_starts_classification",
    "test_dev_export_coverage_windows",
    "test_development_classifier_command_unchanged",
    "test_development_command_still_byte_identical",
    "test_every_development_session_has_a_state_for_every_candle_and_still_verifies",
    "test_every_session_view_agrees_with_the_replay_output_and_verifies",
    "test_export_coverage_never_parses_prices",
    "test_gate_refuses",
    "test_http_routes_are_get_only_and_hostguarded",
    "test_listing_shows_only_the_seven_development_sessions",
    "test_mismatched_closing_record_is_refused",
    "test_missing_closing_record_and_before_close_are_refused",
    "test_no_setup_sessions_explain_why",
    "test_real_protocol_values_refuse_now",
    "test_refuses_altered_frozen_output_or_evaluation_run",
    "test_refuses_altered_revc_output",
    "test_refuses_candle_at_or_after_cutoff",
    "test_refuses_closing_record_for_another_protocol",
    "test_refuses_export_not_in_closing_record",
    "test_refuses_non_evaluation_classifier_output",
    "test_refuses_when_development_classification_differs",
    "test_reserve_coverage_needs_approval_and_sample_calendar",
    "test_residual_gaps_last_attempt_is_chosen",
    "test_state_at_close_20_nov_matches_the_owner_walkthrough",
    "test_state_at_close_23_nov_expires_on_the_10_25_candle",
    "test_synthetic_happy_path",
    "test_tampered_replay_output_is_refused",
    "test_valid_synthetic_closing_record_passes",
    "test_weekly_checks_are_not_closing_attempts",
    "test_weekly_reserve_journal_check_with_approval",
    "test_zero_signals_reports_na",
}


def pytest_collection_modifyitems(items):
    if RECORDED.exists():
        return
    skip = pytest.mark.skip(reason="needs the recorded broker price export, which is not published")
    for item in items:
        if item.originalname in NEEDS_RECORDED:
            item.add_marker(skip)

T0 = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += timedelta(seconds=s)


@pytest.fixture(scope="session")
def test_dsn():
    cfg = Config(mode="fixture", dbname="session_ledger_test")
    admin = f"host={cfg.pg_socket} port={cfg.pg_port} user=sessionledger dbname=postgres"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS session_ledger_test WITH (FORCE)")
        c.execute("CREATE DATABASE session_ledger_test")
    db.migrate(cfg.dsn)
    return cfg.dsn


@pytest.fixture()
def conn(test_dsn):
    c = db.connect(test_dsn, autocommit=True)
    c.execute("TRUNCATE events, ingest_rejections, account_bindings RESTART IDENTITY CASCADE")
    yield c
    c.close()


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def cfg(test_dsn, tmp_path):
    c = Config(mode="fixture", dbname="session_ledger_test", mailbox=tmp_path / "mb")
    return c


@pytest.fixture()
def pub(tmp_path, clock):
    return Publisher(tmp_path / "mb", account="A", session="sessA", clock=clock, seed=1)


def feed(conn, env, clock, source="fixture-publisher"):
    from sessionledger.ingest import ingest
    return ingest(conn, json.dumps(env), source, clock())
