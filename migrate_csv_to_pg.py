from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd
from sqlalchemy import inspect, text

from contract_validator import format_validation_messages, validate_consolidated_dataframe
from database import engine as configured_engine
from sii_excel_etl import generar_id_reporte

logger = logging.getLogger(__name__)

SCHEMA = "public"
PRODUCTION_TABLE = "infonavit_historico"
STAGING_TABLE = "infonavit_historico_stg"
BACKUP_TABLE = "infonavit_historico_resp"
ADVISORY_LOCK_NAME = "infonavit_historico_authoritative_sync"

REQUIRED_COLUMNS = [
    "id_reporte",
    "anio",
    "estado",
    "mes",
    "linea",
    "producto",
    "metrica",
    "valor",
    "periodicidad",
    "fuente",
    "timestamp",
]
DIMENSION_COLUMNS = ["anio", "mes", "estado", "linea", "producto", "metrica"]
BUSINESS_COLUMNS = ["valor", "periodicidad", "fuente"]
METRIC_CREDIT = "Número de créditos formalizados"
METRIC_AMOUNT = "Monto de crédito Infonavit"
MONEY_TOLERANCE = 0.01


class MigrationError(RuntimeError):
    """Error seguro y esperado durante preflight o sincronizacion."""


@dataclass(frozen=True, order=True)
class Period:
    year: int
    month: int

    @property
    def label(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"


@dataclass
class MigrationOutcome:
    ok: bool
    mode: str
    batch_id: str
    report_json: str | None = None
    report_csv: str | None = None
    backup_file: str | None = None
    error: str | None = None

    def __bool__(self) -> bool:
        return self.ok


def parse_period(value: str) -> Period:
    try:
        year_text, month_text = value.split("-", 1)
        period = Period(int(year_text), int(month_text))
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"Periodo invalido '{value}'; usa YYYY-MM.") from exc
    if period.year <= 0 or not 1 <= period.month <= 12:
        raise argparse.ArgumentTypeError(f"Periodo invalido '{value}'; usa YYYY-MM.")
    return period


def periods_from_manifest(path: str | Path) -> set[Period]:
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise MigrationError(f"Manifest no encontrado: {manifest_path}")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationError(f"Manifest ilegible o invalido: {manifest_path}") from exc
    synchronization = payload.get("synchronization")
    if not isinstance(synchronization, list) or not synchronization:
        raise MigrationError("El manifest no contiene periodos en synchronization[].")
    try:
        periods = {Period(int(item["anio"]), int(item["mes"])) for item in synchronization}
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrationError("El manifest contiene periodos invalidos en synchronization[].") from exc
    if any(p.year <= 0 or not 1 <= p.month <= 12 for p in periods):
        raise MigrationError("El manifest contiene periodos fuera de rango.")
    return periods


def csv_periods(df: pd.DataFrame) -> set[Period]:
    return {
        Period(int(year), int(month))
        for year, month in df[["anio", "mes"]].drop_duplicates().itertuples(index=False)
    }


def resolve_authorized_periods(
    df: pd.DataFrame,
    *,
    manifest_path: str | None = None,
    explicit_periods: Iterable[Period] | None = None,
    all_periods: bool = False,
) -> set[Period]:
    strategies = int(bool(manifest_path)) + int(bool(explicit_periods)) + int(bool(all_periods))
    if strategies != 1:
        raise MigrationError(
            "Debe indicarse exactamente una estrategia: --manifest-path, --period o --all-periods."
        )
    if manifest_path:
        periods = periods_from_manifest(manifest_path)
    elif explicit_periods:
        periods = set(explicit_periods)
    else:
        periods = csv_periods(df)
    available = csv_periods(df)
    missing = periods - available
    if missing:
        labels = ", ".join(p.label for p in sorted(missing))
        raise MigrationError(f"Los periodos solicitados no existen en el CSV: {labels}")
    return periods


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_csv_strict(csv_path: str | Path) -> tuple[pd.DataFrame, str]:
    path = Path(csv_path)
    if not path.is_file():
        raise MigrationError(f"CSV no encontrado: {path}")
    try:
        df = pd.read_csv(path, low_memory=False)
    except Exception as exc:
        raise MigrationError(f"No se pudo leer el CSV: {path}") from exc

    validation = validate_consolidated_dataframe(
        df,
        valid_metrics=[METRIC_AMOUNT, METRIC_CREDIT],
        require_unique_id=True,
    )
    if not validation.ok:
        raise MigrationError(" | ".join(format_validation_messages(validation)))
    missing = [column for column in REQUIRED_COLUMNS if column not in df.columns]
    if missing:
        raise MigrationError(f"Faltan columnas obligatorias: {missing}")
    for column in REQUIRED_COLUMNS:
        invalid = df[column].isna()
        if df[column].dtype == object:
            invalid = invalid | df[column].astype(str).str.strip().eq("")
        if invalid.any():
            raise MigrationError(f"La columna {column} contiene {int(invalid.sum())} nulos/vacios.")

    dimension_duplicates = int(df.duplicated(DIMENSION_COLUMNS, keep=False).sum())
    if dimension_duplicates:
        raise MigrationError(
            f"El CSV contiene {dimension_duplicates} filas con clave dimensional duplicada."
        )
    expected_ids = df.apply(generar_id_reporte, axis=1)
    mismatched_ids = int((df["id_reporte"].astype(str) != expected_ids).sum())
    if mismatched_ids:
        raise MigrationError(
            f"El CSV contiene {mismatched_ids} id_reporte inconsistentes con sus dimensiones."
        )
    df["anio"] = pd.to_numeric(df["anio"], errors="raise").astype(int)
    df["mes"] = pd.to_numeric(df["mes"], errors="raise").astype(int)
    df["estado"] = pd.to_numeric(df["estado"], errors="raise").astype(int)
    df["valor"] = pd.to_numeric(df["valor"], errors="raise")
    return df[REQUIRED_COLUMNS].copy(), sha256_file(path)


def _qualified(table: str) -> str:
    return f'"{SCHEMA}"."{table}"'


def _table_metadata(connection, table: str) -> dict:
    inspector = inspect(connection)
    exists = inspector.has_table(table, schema=SCHEMA)
    if not exists:
        return {
            "exists": False,
            "columns": [],
            "primary_key": [],
            "indexes": [],
            "unique_constraints": [],
        }
    columns = inspector.get_columns(table, schema=SCHEMA)
    pk = inspector.get_pk_constraint(table, schema=SCHEMA) or {}
    indexes = inspector.get_indexes(table, schema=SCHEMA) or []
    uniques = inspector.get_unique_constraints(table, schema=SCHEMA) or []
    return {
        "exists": True,
        "columns": [
            {
                "name": item["name"],
                "type": str(item["type"]),
                "nullable": bool(item.get("nullable", True)),
                "default": str(item.get("default")) if item.get("default") is not None else None,
            }
            for item in columns
        ],
        "primary_key": pk.get("constrained_columns") or [],
        "indexes": indexes,
        "unique_constraints": uniques,
    }


def _has_unique_id(metadata: dict) -> bool:
    if metadata.get("primary_key") == ["id_reporte"]:
        return True
    for item in metadata.get("indexes", []) + metadata.get("unique_constraints", []):
        columns = item.get("column_names") or item.get("constrained_columns") or []
        if item.get("unique", True) and columns == ["id_reporte"]:
            return True
    return False


def _scalar(connection, sql: str, params: dict | None = None):
    return connection.execute(text(sql), params or {}).scalar()


def _table_counts(connection, table: str) -> dict:
    row = connection.execute(
        text(
            f"SELECT COUNT(*) AS rows, COUNT(DISTINCT id_reporte) AS unique_ids "
            f"FROM {_qualified(table)}"
        )
    ).mappings().one()
    duplicates = _scalar(
        connection,
        f"SELECT COUNT(*) FROM (SELECT id_reporte FROM {_qualified(table)} "
        "GROUP BY id_reporte HAVING COUNT(*) > 1) d",
    )
    return {"rows": int(row["rows"]), "unique_ids": int(row["unique_ids"]), "duplicate_groups": int(duplicates)}


def _period_totals(connection, table: str) -> list[dict]:
    rows = connection.execute(
        text(
            f"SELECT anio, mes, COUNT(*) AS rows, "
            "COALESCE(SUM(CASE WHEN metrica = :credit THEN valor ELSE 0 END), 0) AS credits, "
            "COALESCE(SUM(CASE WHEN metrica = :amount THEN valor ELSE 0 END), 0) AS amount "
            f"FROM {_qualified(table)} GROUP BY anio, mes ORDER BY anio, mes"
        ),
        {"credit": METRIC_CREDIT, "amount": METRIC_AMOUNT},
    ).mappings()
    return [dict(row) for row in rows]


def _privileges(connection, current_user: str) -> dict:
    required = {
        PRODUCTION_TABLE: ["SELECT", "INSERT", "UPDATE", "DELETE"],
        STAGING_TABLE: ["SELECT", "INSERT", "DELETE", "TRUNCATE"],
        BACKUP_TABLE: ["SELECT"],
    }
    output = {}
    for table, privileges in required.items():
        output[table] = {}
        for privilege in privileges:
            output[table][privilege] = bool(
                _scalar(
                    connection,
                    "SELECT has_table_privilege(:user, :table, :privilege)",
                    {"user": current_user, "table": f"{SCHEMA}.{table}", "privilege": privilege},
                )
            )
    return output


def preflight(connection, *, require_write_permissions: bool) -> dict:
    current_user = str(_scalar(connection, "SELECT current_user"))
    metadata = {}
    counts = {}
    totals = {}
    for table in (PRODUCTION_TABLE, STAGING_TABLE, BACKUP_TABLE):
        info = _table_metadata(connection, table)
        if not info["exists"]:
            raise MigrationError(f"Falta la tabla requerida {SCHEMA}.{table}.")
        metadata[table] = info
        counts[table] = _table_counts(connection, table)
        totals[table] = _period_totals(connection, table)

    column_maps = {
        table: {column["name"]: column for column in info["columns"]}
        for table, info in metadata.items()
    }
    for table, columns in column_maps.items():
        missing = set(REQUIRED_COLUMNS) - set(columns)
        if missing:
            raise MigrationError(f"{SCHEMA}.{table} carece de columnas requeridas: {sorted(missing)}")
    for column in REQUIRED_COLUMNS:
        prod_type = column_maps[PRODUCTION_TABLE][column]["type"].lower()
        stg_type = column_maps[STAGING_TABLE][column]["type"].lower()
        if prod_type != stg_type:
            raise MigrationError(
                f"Tipo incompatible para {column}: produccion={prod_type}, staging={stg_type}. "
                "Se requiere una migracion SQL separada."
            )
    if not _has_unique_id(metadata[PRODUCTION_TABLE]):
        raise MigrationError(
            "Produccion no tiene unicidad de id_reporte; se requiere una migracion SQL separada."
        )
    if counts[PRODUCTION_TABLE]["duplicate_groups"]:
        raise MigrationError("Produccion contiene id_reporte duplicados.")

    privileges = _privileges(connection, current_user)
    if require_write_permissions:
        missing_privileges = [
            f"{table}:{privilege}"
            for table, values in privileges.items()
            for privilege, granted in values.items()
            if not granted
        ]
        if missing_privileges:
            raise MigrationError(f"Permisos insuficientes: {', '.join(missing_privileges)}")
    return {
        "current_user": current_user,
        "metadata": metadata,
        "counts": counts,
        "period_totals": totals,
        "privileges": privileges,
    }


def _row_fingerprint(connection, table: str) -> dict:
    columns_sql = ", ".join(REQUIRED_COLUMNS)
    row = connection.execute(
        text(
            "SELECT COUNT(*) AS rows, COALESCE(MD5(STRING_AGG(row_hash, '' ORDER BY id_reporte)), MD5('')) AS hash "
            "FROM (SELECT id_reporte, MD5(CONCAT_WS('|', "
            f"{columns_sql})) AS row_hash FROM {_qualified(table)}) q"
        )
    ).mappings().one()
    return {"rows": int(row["rows"]), "hash": row["hash"]}


def compare_backup_table(connection) -> dict:
    prod = _qualified(PRODUCTION_TABLE)
    backup = _qualified(BACKUP_TABLE)
    columns = ", ".join(REQUIRED_COLUMNS)
    prod_minus_backup = int(
        _scalar(connection, f"SELECT COUNT(*) FROM (SELECT {columns} FROM {prod} EXCEPT SELECT {columns} FROM {backup}) q")
    )
    backup_minus_prod = int(
        _scalar(connection, f"SELECT COUNT(*) FROM (SELECT {columns} FROM {backup} EXCEPT SELECT {columns} FROM {prod}) q")
    )
    result = {
        "production": _table_counts(connection, PRODUCTION_TABLE),
        "backup": _table_counts(connection, BACKUP_TABLE),
        "production_minus_backup": prod_minus_backup,
        "backup_minus_production": backup_minus_prod,
        "production_totals": _period_totals(connection, PRODUCTION_TABLE),
        "backup_totals": _period_totals(connection, BACKUP_TABLE),
    }
    result["matches"] = prod_minus_backup == 0 and backup_minus_prod == 0
    return result


def _period_predicate(periods: Sequence[Period], prefix: str = "p") -> tuple[str, dict]:
    clauses = []
    params = {}
    for index, period in enumerate(sorted(periods)):
        year_key, month_key = f"{prefix}_year_{index}", f"{prefix}_month_{index}"
        clauses.append(f"(anio = :{year_key} AND mes = :{month_key})")
        params[year_key], params[month_key] = period.year, period.month
    if not clauses:
        raise MigrationError("No hay periodos autorizados.")
    return "(" + " OR ".join(clauses) + ")", params


def _read_authorized(connection, table: str, periods: Sequence[Period]) -> pd.DataFrame:
    predicate, params = _period_predicate(periods)
    return pd.read_sql_query(
        text(f"SELECT {', '.join(REQUIRED_COLUMNS)} FROM {_qualified(table)} WHERE {predicate}"),
        connection,
        params=params,
    )


def classify_changes(production: pd.DataFrame, staging: pd.DataFrame, periods: Sequence[Period]) -> list[dict]:
    production = production.copy()
    staging = staging.copy()
    production["id_reporte"] = production["id_reporte"].astype(str)
    staging["id_reporte"] = staging["id_reporte"].astype(str)
    prod_index = production.set_index("id_reporte", drop=False)
    stg_index = staging.set_index("id_reporte", drop=False)
    rows = []
    for period in sorted(periods):
        prod = production[(production["anio"].astype(int) == period.year) & (production["mes"].astype(int) == period.month)]
        stg = staging[(staging["anio"].astype(int) == period.year) & (staging["mes"].astype(int) == period.month)]
        prod_ids, stg_ids = set(prod["id_reporte"]), set(stg["id_reporte"])
        common = prod_ids & stg_ids
        modified = 0
        unchanged = 0
        for report_id in common:
            before, after = prod_index.loc[report_id], stg_index.loc[report_id]
            numeric_dimensions = ("anio", "mes", "estado")
            numeric_changed = any(
                float(before[col]) != float(after[col]) for col in numeric_dimensions
            )
            text_changed_dimension = any(
                str(before[col]) != str(after[col])
                for col in DIMENSION_COLUMNS
                if col not in numeric_dimensions
            )
            if numeric_changed or text_changed_dimension:
                raise MigrationError(f"Dimensiones inconsistentes para id_reporte {report_id}.")
            value_changed = abs(float(before["valor"]) - float(after["valor"])) > 1e-9
            text_changed = any(str(before[col]) != str(after[col]) for col in ("periodicidad", "fuente"))
            if value_changed or text_changed:
                modified += 1
            else:
                unchanged += 1

        def metric_total(frame: pd.DataFrame, metric: str) -> float:
            return float(pd.to_numeric(frame.loc[frame["metrica"] == metric, "valor"], errors="coerce").sum())

        credits_before, credits_after = metric_total(prod, METRIC_CREDIT), metric_total(stg, METRIC_CREDIT)
        amount_before, amount_after = metric_total(prod, METRIC_AMOUNT), metric_total(stg, METRIC_AMOUNT)
        rows.append(
            {
                "anio": period.year,
                "mes": period.month,
                "filas_produccion": len(prod),
                "filas_staging": len(stg),
                "agregadas": len(stg_ids - prod_ids),
                "modificadas": modified,
                "eliminadas": len(prod_ids - stg_ids),
                "sin_cambio": unchanged,
                "creditos_antes": credits_before,
                "creditos_despues": credits_after,
                "diferencia_creditos": credits_after - credits_before,
                "monto_antes": amount_before,
                "monto_despues": amount_after,
                "diferencia_monto": amount_after - amount_before,
            }
        )
    return rows


def validate_staging(connection, df: pd.DataFrame) -> None:
    counts = _table_counts(connection, STAGING_TABLE)
    if counts["rows"] != len(df) or counts["unique_ids"] != len(df) or counts["duplicate_groups"]:
        raise MigrationError("Staging no reproduce los conteos e IDs unicos del CSV.")
    db_periods = {
        Period(int(row["anio"]), int(row["mes"])) for row in _period_totals(connection, STAGING_TABLE)
    }
    if db_periods != csv_periods(df):
        raise MigrationError("Staging no reproduce los periodos del CSV.")
    stg = pd.read_sql_query(
        text(f"SELECT {', '.join(REQUIRED_COLUMNS)} FROM {_qualified(STAGING_TABLE)}"), connection
    )
    if set(stg["id_reporte"].astype(str)) != set(df["id_reporte"].astype(str)):
        raise MigrationError("Staging no reproduce los IDs del CSV.")
    expected = classify_changes(df.iloc[0:0].copy(), df, sorted(csv_periods(df)))
    observed = classify_changes(stg.iloc[0:0].copy(), stg, sorted(csv_periods(stg)))
    for left, right in zip(expected, observed):
        if left["filas_staging"] != right["filas_staging"]:
            raise MigrationError("Staging no reproduce conteos por periodo.")
        if abs(left["creditos_despues"] - right["creditos_despues"]) > 1e-9:
            raise MigrationError("Staging no reproduce créditos por periodo.")
        if abs(left["monto_despues"] - right["monto_despues"]) > MONEY_TOLERANCE:
            raise MigrationError("Staging no reproduce montos por periodo.")


def create_local_backup(
    production_rows: pd.DataFrame,
    *,
    batch_id: str,
    periods: Sequence[Period],
    current_user: str,
    output_root: str | Path = "respaldos/postgresql",
) -> tuple[str, str]:
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_path = root / f"infonavit_historico_pre_sync_{timestamp}_{batch_id}.csv.gz"
    metadata_path = backup_path.with_suffix(backup_path.suffix + ".json")
    with gzip.open(backup_path, "wt", encoding="utf-8", newline="") as target:
        production_rows.to_csv(target, index=False)
    backup_hash = sha256_file(backup_path)
    credits = float(production_rows.loc[production_rows["metrica"] == METRIC_CREDIT, "valor"].sum())
    amount = float(production_rows.loc[production_rows["metrica"] == METRIC_AMOUNT, "valor"].sum())
    metadata = {
        "batch_id": batch_id,
        "sha256": backup_hash,
        "rows": len(production_rows),
        "periods": [period.label for period in sorted(periods)],
        "credits": credits,
        "amount": amount,
        "current_user": current_user,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(backup_path), str(metadata_path)


def _load_staging(connection, df: pd.DataFrame) -> None:
    connection.execute(text(f"TRUNCATE TABLE {_qualified(STAGING_TABLE)}"))
    df.to_sql(
        STAGING_TABLE,
        connection,
        schema=SCHEMA,
        if_exists="append",
        index=False,
        chunksize=5000,
        method="multi",
    )


def promote_authorized_periods(connection, df: pd.DataFrame, periods: Sequence[Period]) -> dict:
    predicate, params = _period_predicate(periods, "scope")
    qualified_prod, qualified_stg = _qualified(PRODUCTION_TABLE), _qualified(STAGING_TABLE)
    dimension_conditions = " OR ".join(
        f"p.{column} IS DISTINCT FROM s.{column}" for column in DIMENSION_COLUMNS
    )
    conflicts = int(
        _scalar(
            connection,
            f"SELECT COUNT(*) FROM {qualified_prod} p JOIN {qualified_stg} s USING (id_reporte) "
            f"WHERE {predicate.replace('anio', 'p.anio').replace('mes', 'p.mes')} AND ({dimension_conditions})",
            params,
        )
    )
    if conflicts:
        raise MigrationError(f"Se detectaron {conflicts} IDs con dimensiones inconsistentes.")

    deleted = connection.execute(
        text(
            f"DELETE FROM {qualified_prod} p WHERE "
            f"{predicate.replace('anio', 'p.anio').replace('mes', 'p.mes')} "
            f"AND NOT EXISTS (SELECT 1 FROM {qualified_stg} s WHERE s.id_reporte = p.id_reporte)"
        ),
        params,
    ).rowcount

    business_changed = (
        "p.valor IS DISTINCT FROM s.valor OR "
        "p.periodicidad IS DISTINCT FROM s.periodicidad OR "
        "p.fuente IS DISTINCT FROM s.fuente"
    )
    updated = connection.execute(
        text(
            f"UPDATE {qualified_prod} p SET valor=s.valor, periodicidad=s.periodicidad, "
            f"fuente=s.fuente, timestamp=s.timestamp FROM {qualified_stg} s "
            f"WHERE p.id_reporte=s.id_reporte AND "
            f"{predicate.replace('anio', 'p.anio').replace('mes', 'p.mes')} AND ({business_changed})"
        ),
        params,
    ).rowcount

    columns = ", ".join(REQUIRED_COLUMNS)
    prefixed = ", ".join(f"s.{column}" for column in REQUIRED_COLUMNS)
    inserted = connection.execute(
        text(
            f"INSERT INTO {qualified_prod} ({columns}) SELECT {prefixed} FROM {qualified_stg} s "
            f"WHERE {predicate.replace('anio', 's.anio').replace('mes', 's.mes')} "
            f"AND NOT EXISTS (SELECT 1 FROM {qualified_prod} p WHERE p.id_reporte=s.id_reporte)"
        ),
        params,
    ).rowcount
    return {"deleted": int(deleted or 0), "updated": int(updated or 0), "inserted": int(inserted or 0)}


def validate_production_after(connection, staging_df: pd.DataFrame, periods: Sequence[Period]) -> None:
    production = _read_authorized(connection, PRODUCTION_TABLE, periods)
    staging = staging_df[
        staging_df.apply(lambda row: Period(int(row["anio"]), int(row["mes"])) in set(periods), axis=1)
    ].copy()
    if set(production["id_reporte"].astype(str)) != set(staging["id_reporte"].astype(str)):
        raise MigrationError("Produccion y staging no tienen los mismos IDs en periodos autorizados.")
    report = classify_changes(production, staging, periods)
    for row in report:
        if row["filas_produccion"] != row["filas_staging"]:
            raise MigrationError("Conteo final inconsistente por periodo.")
        if abs(row["diferencia_creditos"]) > 1e-9:
            raise MigrationError("Créditos finales no coinciden con staging.")
        if abs(row["diferencia_monto"]) > MONEY_TOLERANCE:
            raise MigrationError("Montos finales no coinciden con staging.")
    counts = _table_counts(connection, PRODUCTION_TABLE)
    if counts["duplicate_groups"]:
        raise MigrationError("Produccion contiene duplicados despues de la promocion.")


def _write_reports(report: dict, comparison: list[dict], output_root: str | Path) -> tuple[str, str]:
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    batch_id = report["batch_id"]
    json_path = root / f"postgresql_sync_{batch_id}.json"
    csv_path = root / f"postgresql_sync_{batch_id}.csv"
    pd.DataFrame(comparison).to_csv(csv_path, index=False, encoding="utf-8-sig")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return str(json_path), str(csv_path)


def _host_anonymized(db_engine) -> str:
    host = str(getattr(db_engine.url, "host", "") or "unknown")
    return hashlib.sha256(host.encode()).hexdigest()[:12]


def migrate(
    csv_path: str = "SII_concentrado_v3.csv",
    *,
    run: bool = False,
    yes: bool = False,
    manifest_path: str | None = None,
    periods: Iterable[Period] | None = None,
    all_periods: bool = False,
    verify_backup_table: bool = False,
    require_backup_match: bool = False,
    db_engine=None,
    report_root: str | Path = "logs/postgresql",
    backup_root: str | Path = "respaldos/postgresql",
) -> MigrationOutcome:
    mode = "run" if run else "dry-run"
    batch_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    report = {
        "batch_id": batch_id,
        "mode": mode,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "result": "started",
        "rollback_reason": None,
    }
    comparison: list[dict] = []
    backup_file = None
    report_json = report_csv = None

    try:
        if run and not yes:
            raise MigrationError("Una ejecucion real requiere --run --yes.")
        df, csv_hash = validate_csv_strict(csv_path)
        authorized = resolve_authorized_periods(
            df,
            manifest_path=manifest_path,
            explicit_periods=periods,
            all_periods=all_periods,
        )
        report.update(
            {
                "csv_path": str(Path(csv_path).resolve()),
                "csv_sha256": csv_hash,
                "csv_rows": len(df),
                "authorized_periods": [period.label for period in sorted(authorized)],
            }
        )

        active_engine = db_engine if db_engine is not None else configured_engine
        if active_engine is None:
            raise MigrationError("No hay un engine PostgreSQL configurado.")
        report["host_anonymized"] = _host_anonymized(active_engine)

        connection = active_engine.connect()
        transaction = connection.begin()
        try:
            preflight_result = preflight(connection, require_write_permissions=run)
            report["preflight"] = preflight_result
            report["current_user"] = preflight_result["current_user"]
            backup_comparison = compare_backup_table(connection) if (verify_backup_table or require_backup_match) else None
            report["backup_table_comparison"] = backup_comparison
            if require_backup_match and not backup_comparison["matches"]:
                raise MigrationError("RESP no coincide con produccion y --require-backup-match esta activo.")

            lock_acquired = bool(
                _scalar(connection, "SELECT pg_try_advisory_xact_lock(hashtext(:lock_name))", {"lock_name": ADVISORY_LOCK_NAME})
            )
            if not lock_acquired:
                raise MigrationError("El advisory lock esta ocupado por otra sincronizacion.")
            report["advisory_lock_acquired"] = True

            resp_before = _row_fingerprint(connection, BACKUP_TABLE)
            outside_predicate, outside_params = _period_predicate(sorted(authorized), "outside")
            outside_before = connection.execute(
                text(
                    f"SELECT COUNT(*) AS rows, COALESCE(MD5(STRING_AGG(id_reporte, '' ORDER BY id_reporte)), MD5('')) AS hash "
                    f"FROM {_qualified(PRODUCTION_TABLE)} WHERE NOT {outside_predicate}"
                ),
                outside_params,
            ).mappings().one()

            _load_staging(connection, df)
            validate_staging(connection, df)
            production_before = _read_authorized(connection, PRODUCTION_TABLE, sorted(authorized))
            staging_authorized = _read_authorized(connection, STAGING_TABLE, sorted(authorized))
            comparison = classify_changes(production_before, staging_authorized, sorted(authorized))
            report["comparison"] = comparison
            report["result"] = "preflight_ready"
            report_json, report_csv = _write_reports(report, comparison, report_root)

            if run:
                backup_file, backup_metadata = create_local_backup(
                    production_before,
                    batch_id=batch_id,
                    periods=sorted(authorized),
                    current_user=preflight_result["current_user"],
                    output_root=backup_root,
                )
                report["local_backup"] = {"file": backup_file, "metadata": backup_metadata}
                changes = promote_authorized_periods(connection, df, sorted(authorized))
                report["applied_changes"] = changes
                expected_changes = {
                    "inserted": sum(row["agregadas"] for row in comparison),
                    "updated": sum(row["modificadas"] for row in comparison),
                    "deleted": sum(row["eliminadas"] for row in comparison),
                }
                if changes != expected_changes:
                    raise MigrationError(
                        f"Conteos aplicados inconsistentes: esperado={expected_changes}, observado={changes}."
                    )
                validate_production_after(connection, df, sorted(authorized))
                report["counts_after"] = _table_counts(connection, PRODUCTION_TABLE)

                outside_after = connection.execute(
                    text(
                        f"SELECT COUNT(*) AS rows, COALESCE(MD5(STRING_AGG(id_reporte, '' ORDER BY id_reporte)), MD5('')) AS hash "
                        f"FROM {_qualified(PRODUCTION_TABLE)} WHERE NOT {outside_predicate}"
                    ),
                    outside_params,
                ).mappings().one()
                if dict(outside_before) != dict(outside_after):
                    raise MigrationError("Se modificaron periodos fuera del alcance autorizado.")
                resp_after = _row_fingerprint(connection, BACKUP_TABLE)
                if resp_before != resp_after:
                    raise MigrationError("La tabla RESP fue modificada durante la sincronizacion.")
                transaction.commit()
                report["result"] = "committed"
            else:
                transaction.rollback()
                report["result"] = "rolled_back_dry_run"
            report["finished_at"] = datetime.now(timezone.utc).isoformat()
        except Exception:
            if transaction.is_active:
                transaction.rollback()
            raise
        finally:
            connection.close()

        report_json, report_csv = _write_reports(report, comparison, report_root)
        return MigrationOutcome(True, mode, batch_id, report_json, report_csv, backup_file)
    except Exception as exc:
        report["result"] = "failed"
        report["rollback_reason"] = str(exc)
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        try:
            report_json, report_csv = _write_reports(report, comparison, report_root)
        except Exception:
            logger.exception("No se pudo escribir el reporte de fallo.")
        logger.exception("Sincronizacion PostgreSQL abortada: %s", exc)
        return MigrationOutcome(False, mode, batch_id, report_json, report_csv, backup_file, str(exc))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sincroniza el CSV consolidado con PostgreSQL de forma autoritativa y transaccional."
    )
    parser.add_argument("--csv-path", default="SII_concentrado_v3.csv")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Valida, carga staging y revierte; es el modo predeterminado.")
    mode.add_argument("--run", action="store_true", help="Solicita una ejecucion real.")
    parser.add_argument("--yes", action="store_true", help="Confirmacion obligatoria para --run.")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--manifest-path")
    scope.add_argument("--period", action="append", type=parse_period, dest="periods")
    scope.add_argument("--all-periods", action="store_true")
    parser.add_argument("--verify-backup-table", action="store_true")
    parser.add_argument("--require-backup-match", action="store_true")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.run and not args.yes:
        logger.error("Migracion no ejecutada: --run requiere --yes.")
        return 2
    if args.require_backup_match and not args.run:
        logger.error("Migracion no ejecutada: --require-backup-match solo es valido con --run.")
        return 2
    strategies = int(bool(args.manifest_path)) + int(bool(args.periods)) + int(bool(args.all_periods))
    if strategies != 1:
        logger.error(
            "Migracion no ejecutada: indica exactamente una estrategia: "
            "--manifest-path, --period o --all-periods."
        )
        return 2
    outcome = migrate(
        csv_path=args.csv_path,
        run=args.run,
        yes=args.yes,
        manifest_path=args.manifest_path,
        periods=args.periods,
        all_periods=args.all_periods,
        verify_backup_table=args.verify_backup_table,
        require_backup_match=args.require_backup_match,
    )
    return 0 if bool(outcome) else 1


if __name__ == "__main__":
    raise SystemExit(main())
