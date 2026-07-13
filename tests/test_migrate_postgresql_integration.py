import os
import uuid

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import migrate_csv_to_pg as migration
from sii_excel_etl import generar_id_reporte


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.postgresql_integration


def row(value=100.0):
    data = {
        "anio": 2026,
        "mes": 1,
        "estado": 1,
        "linea": "Línea II",
        "producto": "Producto A",
        "metrica": migration.METRIC_AMOUNT,
        "valor": value,
        "periodicidad": "mensual",
        "fuente": "INFONAVIT_SII",
        "timestamp": "2026-07-13 10:00:00",
    }
    data["id_reporte"] = generar_id_reporte(data)
    return data


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL no configurado")
def test_authoritative_dry_run_and_run_with_isolated_tables(tmp_path, monkeypatch):
    engine = create_engine(TEST_DATABASE_URL)
    suffix = uuid.uuid4().hex[:10]
    production = f"infonavit_historico_test_{suffix}"
    staging = f"infonavit_historico_stg_test_{suffix}"
    backup = f"infonavit_historico_resp_test_{suffix}"
    monkeypatch.setattr(migration, "PRODUCTION_TABLE", production)
    monkeypatch.setattr(migration, "STAGING_TABLE", staging)
    monkeypatch.setattr(migration, "BACKUP_TABLE", backup)
    create_sql = """
        CREATE TABLE public.{table} (
            id_reporte TEXT NOT NULL,
            anio INTEGER NOT NULL,
            estado INTEGER NOT NULL,
            mes INTEGER NOT NULL,
            linea TEXT NOT NULL,
            producto TEXT NOT NULL,
            metrica TEXT NOT NULL,
            valor DOUBLE PRECISION NOT NULL,
            periodicidad TEXT NOT NULL,
            fuente TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
    """
    try:
        with engine.begin() as connection:
            for table in (production, staging, backup):
                connection.execute(text(create_sql.format(table=table)))
            connection.execute(
                text(f"CREATE UNIQUE INDEX uq_{suffix} ON public.{production} (id_reporte)")
            )
            pd.DataFrame([row(100)]).to_sql(
                production, connection, schema="public", if_exists="append", index=False
            )
            pd.DataFrame([row(100)]).to_sql(
                backup, connection, schema="public", if_exists="append", index=False
            )

        csv_path = tmp_path / "input.csv"
        pd.DataFrame([row(250)])[migration.REQUIRED_COLUMNS].to_csv(csv_path, index=False)
        dry = migration.migrate(
            csv_path,
            all_periods=True,
            db_engine=engine,
            report_root=tmp_path / "reports",
        )
        assert dry.ok
        with engine.connect() as connection:
            assert connection.execute(text(f"SELECT valor FROM public.{production}")).scalar() == 100
            assert connection.execute(text(f"SELECT COUNT(*) FROM public.{staging}")).scalar() == 0

        real = migration.migrate(
            csv_path,
            run=True,
            yes=True,
            all_periods=True,
            verify_backup_table=True,
            require_backup_match=True,
            db_engine=engine,
            report_root=tmp_path / "reports",
            backup_root=tmp_path / "backups",
        )
        assert real.ok
        with engine.connect() as connection:
            assert connection.execute(text(f"SELECT valor FROM public.{production}")).scalar() == 250
            assert connection.execute(text(f"SELECT valor FROM public.{backup}")).scalar() == 100
    finally:
        with engine.begin() as connection:
            for table in (staging, production, backup):
                connection.execute(text(f"DROP TABLE IF EXISTS public.{table}"))
        engine.dispose()
