import json
from pathlib import Path

import pandas as pd
import pytest

import migrate_csv_to_pg as migration
from sii_excel_etl import generar_id_reporte


def make_row(
    *,
    year=2026,
    month=1,
    state=1,
    product="Producto A",
    metric=migration.METRIC_AMOUNT,
    value=100.0,
    timestamp="2026-07-13 10:00:00",
):
    row = {
        "anio": year,
        "mes": month,
        "estado": state,
        "linea": "Línea II",
        "producto": product,
        "metrica": metric,
        "valor": value,
        "periodicidad": "mensual",
        "fuente": "INFONAVIT_SII",
        "timestamp": timestamp,
    }
    row["id_reporte"] = generar_id_reporte(row)
    return row


def write_csv(path: Path, rows):
    pd.DataFrame(rows)[migration.REQUIRED_COLUMNS].to_csv(path, index=False)


def test_validate_csv_strict_accepts_valid_file(tmp_path):
    path = tmp_path / "valid.csv"
    write_csv(path, [make_row()])

    df, digest = migration.validate_csv_strict(path)

    assert len(df) == 1
    assert len(digest) == 64


def test_validate_csv_strict_rejects_missing_file(tmp_path):
    with pytest.raises(migration.MigrationError, match="no encontrado"):
        migration.validate_csv_strict(tmp_path / "missing.csv")


def test_validate_csv_strict_rejects_duplicate_id(tmp_path):
    path = tmp_path / "duplicate.csv"
    row = make_row()
    write_csv(path, [row, row])

    with pytest.raises(migration.MigrationError, match="duplicado"):
        migration.validate_csv_strict(path)


def test_validate_csv_strict_rejects_dimension_duplicate(tmp_path):
    path = tmp_path / "dimension.csv"
    first = make_row(value=100)
    second = dict(first, valor=200, id_reporte="otro-id")
    write_csv(path, [first, second])

    with pytest.raises(migration.MigrationError, match="dimensional duplicada"):
        migration.validate_csv_strict(path)


def test_validate_csv_strict_rejects_id_not_matching_dimensions(tmp_path):
    path = tmp_path / "wrong-id.csv"
    write_csv(path, [dict(make_row(), id_reporte="incorrecto")])

    with pytest.raises(migration.MigrationError, match="inconsistentes"):
        migration.validate_csv_strict(path)


def test_validate_csv_strict_rejects_empty_required_value(tmp_path):
    path = tmp_path / "empty.csv"
    write_csv(path, [dict(make_row(), fuente="")])

    with pytest.raises(migration.MigrationError, match="nulos/vacios"):
        migration.validate_csv_strict(path)


def test_validate_csv_strict_rejects_unknown_metric(tmp_path):
    path = tmp_path / "metric.csv"
    row = make_row(metric="Métrica inventada")
    write_csv(path, [row])

    with pytest.raises(migration.MigrationError, match="Metricas no reconocidas"):
        migration.validate_csv_strict(path)


@pytest.mark.parametrize("value", ["2026-01", "2026-12"])
def test_parse_period(value):
    period = migration.parse_period(value)
    assert period.label == value


@pytest.mark.parametrize("value", ["2026", "2026-00", "2026-13", "x-01"])
def test_parse_period_rejects_invalid_values(value):
    with pytest.raises(Exception):
        migration.parse_period(value)


def test_periods_from_real_manifest_contract(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps({"synchronization": [{"anio": 2026, "mes": 1}, {"anio": 2026, "mes": 2}]}),
        encoding="utf-8",
    )

    periods = migration.periods_from_manifest(path)

    assert periods == {migration.Period(2026, 1), migration.Period(2026, 2)}


def test_manifest_without_synchronization_is_rejected(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"files": []}), encoding="utf-8")

    with pytest.raises(migration.MigrationError, match="synchronization"):
        migration.periods_from_manifest(path)


def test_resolve_explicit_periods():
    df = pd.DataFrame([make_row(month=1), make_row(month=2)])
    periods = migration.resolve_authorized_periods(
        df, explicit_periods=[migration.Period(2026, 1)]
    )
    assert periods == {migration.Period(2026, 1)}


def test_resolve_all_periods():
    df = pd.DataFrame([make_row(month=1), make_row(month=2)])
    assert migration.resolve_authorized_periods(df, all_periods=True) == {
        migration.Period(2026, 1),
        migration.Period(2026, 2),
    }


def test_resolve_rejects_period_missing_from_csv():
    df = pd.DataFrame([make_row(month=1)])
    with pytest.raises(migration.MigrationError, match="no existen"):
        migration.resolve_authorized_periods(
            df, explicit_periods=[migration.Period(2026, 2)]
        )


def test_resolve_requires_exactly_one_strategy():
    df = pd.DataFrame([make_row()])
    with pytest.raises(migration.MigrationError, match="exactamente una"):
        migration.resolve_authorized_periods(df)
    with pytest.raises(migration.MigrationError, match="exactamente una"):
        migration.resolve_authorized_periods(
            df, explicit_periods=[migration.Period(2026, 1)], all_periods=True
        )


def test_classification_covers_added_modified_deleted_and_unchanged():
    unchanged = make_row(product="Sin cambio", value=10)
    modified_before = make_row(product="Modificado", value=20)
    deleted = make_row(product="Eliminado", value=30)
    modified_after = dict(modified_before, valor=25, timestamp="nuevo")
    added = make_row(product="Agregado", value=40)

    report = migration.classify_changes(
        pd.DataFrame([unchanged, modified_before, deleted]),
        pd.DataFrame([unchanged, modified_after, added]),
        [migration.Period(2026, 1)],
    )[0]

    assert report["agregadas"] == 1
    assert report["modificadas"] == 1
    assert report["eliminadas"] == 1
    assert report["sin_cambio"] == 1


def test_timestamp_change_is_not_a_modification():
    before = make_row(timestamp="antes")
    after = dict(before, timestamp="despues")

    report = migration.classify_changes(
        pd.DataFrame([before]), pd.DataFrame([after]), [migration.Period(2026, 1)]
    )[0]

    assert report["modificadas"] == 0
    assert report["sin_cambio"] == 1


def test_dimension_change_for_same_id_is_rejected():
    before = make_row(product="A")
    after = dict(before, producto="B")

    with pytest.raises(migration.MigrationError, match="Dimensiones inconsistentes"):
        migration.classify_changes(
            pd.DataFrame([before]), pd.DataFrame([after]), [migration.Period(2026, 1)]
        )


def test_second_classification_has_zero_changes():
    rows = [make_row(), make_row(metric=migration.METRIC_CREDIT, value=2)]
    report = migration.classify_changes(
        pd.DataFrame(rows), pd.DataFrame(rows), [migration.Period(2026, 1)]
    )[0]
    assert report["agregadas"] == 0
    assert report["modificadas"] == 0
    assert report["eliminadas"] == 0
    assert report["sin_cambio"] == 2


def test_classification_totals_credits_and_amount():
    before = [
        make_row(metric=migration.METRIC_CREDIT, value=1),
        make_row(metric=migration.METRIC_AMOUNT, value=100),
    ]
    after = [
        make_row(metric=migration.METRIC_CREDIT, value=3),
        make_row(metric=migration.METRIC_AMOUNT, value=250),
    ]
    report = migration.classify_changes(
        pd.DataFrame(before), pd.DataFrame(after), [migration.Period(2026, 1)]
    )[0]
    assert report["diferencia_creditos"] == 2
    assert report["diferencia_monto"] == 150


def test_local_backup_and_metadata(tmp_path):
    rows = pd.DataFrame([make_row()])
    backup, metadata = migration.create_local_backup(
        rows,
        batch_id="batch",
        periods=[migration.Period(2026, 1)],
        current_user="migration_user",
        output_root=tmp_path,
    )
    payload = json.loads(Path(metadata).read_text(encoding="utf-8"))
    assert Path(backup).is_file()
    assert payload["rows"] == 1
    assert payload["periods"] == ["2026-01"]
    assert len(payload["sha256"]) == 64


def test_local_backup_failure_is_propagated(tmp_path, monkeypatch):
    def fail_open(*args, **kwargs):
        raise OSError("backup failed")

    monkeypatch.setattr(migration.gzip, "open", fail_open)
    with pytest.raises(OSError, match="backup failed"):
        migration.create_local_backup(
            pd.DataFrame([make_row()]),
            batch_id="batch",
            periods=[migration.Period(2026, 1)],
            current_user="user",
            output_root=tmp_path,
        )


def test_cli_default_is_dry_run(monkeypatch):
    received = {}

    def fake_migrate(csv_path, **kwargs):
        received.update(kwargs)
        return migration.MigrationOutcome(True, "dry-run", "batch")

    monkeypatch.setattr(migration, "migrate", fake_migrate)
    assert migration.main(["--period", "2026-01"]) == 0
    assert received["run"] is False
    assert received["yes"] is False


def test_cli_rejects_require_backup_match_in_dry_run():
    assert migration.main(["--period", "2026-01", "--require-backup-match"]) == 2


def test_programmatic_migrate_cannot_run_without_yes(tmp_path):
    path = tmp_path / "valid.csv"
    write_csv(path, [make_row()])

    outcome = migration.migrate(
        path,
        run=True,
        yes=False,
        all_periods=True,
        report_root=tmp_path / "reports",
    )

    assert not outcome.ok
    assert "--run --yes" in outcome.error


def test_report_files_are_generated(tmp_path):
    report = {"batch_id": "batch", "result": "rolled_back_dry_run"}
    comparison = [{"anio": 2026, "mes": 1, "agregadas": 0}]

    json_path, csv_path = migration._write_reports(report, comparison, tmp_path)

    assert Path(json_path).is_file()
    assert Path(csv_path).is_file()


def table_metadata(*, exists=True, unique=True):
    indexes = [{"name": "uq_id", "column_names": ["id_reporte"], "unique": True}] if unique else []
    return {
        "exists": exists,
        "columns": [
            {"name": column, "type": "TEXT", "nullable": False, "default": None}
            for column in migration.REQUIRED_COLUMNS
        ],
        "primary_key": [],
        "indexes": indexes,
        "unique_constraints": [],
    }


def prepare_preflight_mocks(monkeypatch, *, missing=None, unique=True, duplicate_groups=0, privileges=True):
    monkeypatch.setattr(
        migration,
        "_table_metadata",
        lambda connection, table: table_metadata(exists=table != missing, unique=unique),
    )
    monkeypatch.setattr(
        migration,
        "_table_counts",
        lambda connection, table: {"rows": 1, "unique_ids": 1, "duplicate_groups": duplicate_groups if table == migration.PRODUCTION_TABLE else 0},
    )
    monkeypatch.setattr(migration, "_period_totals", lambda connection, table: [])
    monkeypatch.setattr(migration, "_scalar", lambda connection, sql, params=None: "migration_user")
    monkeypatch.setattr(
        migration,
        "_privileges",
        lambda connection, user: {
            migration.PRODUCTION_TABLE: {"SELECT": privileges, "INSERT": privileges, "UPDATE": privileges, "DELETE": privileges},
            migration.STAGING_TABLE: {"SELECT": privileges, "INSERT": privileges, "DELETE": privileges, "TRUNCATE": privileges},
            migration.BACKUP_TABLE: {"SELECT": privileges},
        },
    )


def test_preflight_rejects_missing_table(monkeypatch):
    prepare_preflight_mocks(monkeypatch, missing=migration.STAGING_TABLE)
    with pytest.raises(migration.MigrationError, match="Falta la tabla"):
        migration.preflight(object(), require_write_permissions=True)


def test_preflight_rejects_missing_unique_constraint(monkeypatch):
    prepare_preflight_mocks(monkeypatch, unique=False)
    with pytest.raises(migration.MigrationError, match="unicidad"):
        migration.preflight(object(), require_write_permissions=True)


def test_preflight_rejects_remote_duplicates(monkeypatch):
    prepare_preflight_mocks(monkeypatch, duplicate_groups=1)
    with pytest.raises(migration.MigrationError, match="duplicados"):
        migration.preflight(object(), require_write_permissions=True)


def test_preflight_rejects_insufficient_permissions_for_run(monkeypatch):
    prepare_preflight_mocks(monkeypatch, privileges=False)
    with pytest.raises(migration.MigrationError, match="Permisos insuficientes"):
        migration.preflight(object(), require_write_permissions=True)


def test_preflight_reports_permissions_without_requiring_them_in_read_phase(monkeypatch):
    prepare_preflight_mocks(monkeypatch, privileges=False)
    result = migration.preflight(object(), require_write_permissions=False)
    assert result["current_user"] == "migration_user"
    assert result["privileges"][migration.PRODUCTION_TABLE]["INSERT"] is False


def test_compare_backup_table_match(monkeypatch):
    monkeypatch.setattr(
        migration,
        "_table_counts",
        lambda connection, table: {"rows": 1, "unique_ids": 1, "duplicate_groups": 0},
    )
    monkeypatch.setattr(migration, "_period_totals", lambda connection, table: [{"anio": 2026, "mes": 1}])
    monkeypatch.setattr(migration, "_scalar", lambda connection, sql, params=None: 0)
    assert migration.compare_backup_table(object())["matches"] is True


def test_compare_backup_table_mismatch(monkeypatch):
    values = iter([1, 0])
    monkeypatch.setattr(
        migration,
        "_table_counts",
        lambda connection, table: {"rows": 1, "unique_ids": 1, "duplicate_groups": 0},
    )
    monkeypatch.setattr(migration, "_period_totals", lambda connection, table: [])
    monkeypatch.setattr(migration, "_scalar", lambda connection, sql, params=None: next(values))
    assert migration.compare_backup_table(object())["matches"] is False


class FakeTransaction:
    def __init__(self):
        self.is_active = True
        self.committed = False
        self.rolled_back = False

    def commit(self):
        self.committed = True
        self.is_active = False

    def rollback(self):
        self.rolled_back = True
        self.is_active = False


class FakeMappings:
    def one(self):
        return {"rows": 0, "hash": "empty"}


class FakeResult:
    rowcount = 0

    def mappings(self):
        return FakeMappings()


class FakeConnection:
    def __init__(self):
        self.transaction = FakeTransaction()
        self.closed = False

    def begin(self):
        return self.transaction

    def execute(self, *args, **kwargs):
        return FakeResult()

    def close(self):
        self.closed = True


class FakeUrl:
    host = "test-host"


class FakeEngine:
    url = FakeUrl()

    def __init__(self):
        self.connection = FakeConnection()

    def connect(self):
        return self.connection


def patch_transaction_dependencies(monkeypatch, source_df, *, lock=True):
    monkeypatch.setattr(
        migration,
        "preflight",
        lambda connection, require_write_permissions: {"current_user": "migration_user", "counts": {}, "metadata": {}, "period_totals": {}, "privileges": {}},
    )
    monkeypatch.setattr(
        migration,
        "_scalar",
        lambda connection, sql, params=None: lock if "pg_try_advisory" in sql else 0,
    )
    monkeypatch.setattr(migration, "_row_fingerprint", lambda connection, table: {"rows": 0, "hash": "same"})
    monkeypatch.setattr(migration, "_load_staging", lambda connection, df: None)
    monkeypatch.setattr(migration, "validate_staging", lambda connection, df: None)
    monkeypatch.setattr(migration, "_read_authorized", lambda connection, table, periods: source_df.copy())


def test_advisory_lock_occupied_aborts_and_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "valid.csv"
    write_csv(path, [make_row()])
    source, _ = migration.validate_csv_strict(path)
    engine = FakeEngine()
    patch_transaction_dependencies(monkeypatch, source, lock=False)

    outcome = migration.migrate(
        path,
        all_periods=True,
        db_engine=engine,
        report_root=tmp_path / "reports",
    )

    assert not outcome.ok
    assert "advisory lock" in outcome.error
    assert engine.connection.transaction.rolled_back


def test_dry_run_rolls_back_staging_and_production(tmp_path, monkeypatch):
    path = tmp_path / "valid.csv"
    write_csv(path, [make_row()])
    source, _ = migration.validate_csv_strict(path)
    engine = FakeEngine()
    patch_transaction_dependencies(monkeypatch, source)

    outcome = migration.migrate(
        path,
        all_periods=True,
        db_engine=engine,
        report_root=tmp_path / "reports",
    )

    assert outcome.ok
    assert outcome.mode == "dry-run"
    assert engine.connection.transaction.rolled_back
    assert not engine.connection.transaction.committed


def test_backup_failure_aborts_before_promotion(tmp_path, monkeypatch):
    path = tmp_path / "valid.csv"
    write_csv(path, [make_row()])
    source, _ = migration.validate_csv_strict(path)
    engine = FakeEngine()
    patch_transaction_dependencies(monkeypatch, source)
    promoted = False

    def fail_backup(*args, **kwargs):
        raise OSError("backup failed")

    def promote(*args, **kwargs):
        nonlocal promoted
        promoted = True
        return {}

    monkeypatch.setattr(migration, "create_local_backup", fail_backup)
    monkeypatch.setattr(migration, "promote_authorized_periods", promote)

    outcome = migration.migrate(
        path,
        run=True,
        yes=True,
        all_periods=True,
        db_engine=engine,
        report_root=tmp_path / "reports",
        backup_root=tmp_path / "backups",
    )

    assert not outcome.ok
    assert "backup failed" in outcome.error
    assert not promoted
    assert engine.connection.transaction.rolled_back
