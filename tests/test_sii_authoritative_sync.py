from pathlib import Path

import pandas as pd
import pytest

import sii_excel_etl
from sii_excel_etl import generar_id_reporte, sincronizar_consolidado_autoritativo


MET_MONTO = "Monto de crédito Infonavit"
MET_CREDITOS = "Número de créditos formalizados"


def _row(*, anio=2026, mes=1, estado=1, producto="Producto A", metrica=MET_MONTO, valor=100.0):
    row = {
        "anio": anio,
        "estado": estado,
        "mes": mes,
        "linea": "Línea II",
        "producto": producto,
        "metrica": metrica,
        "valor": valor,
        "periodicidad": "mensual",
        "fuente": "INFONAVIT_SII",
        "timestamp": "2026-07-13 10:00:00",
    }
    row["id_reporte"] = generar_id_reporte(row)
    return row


def _write(path, rows):
    pd.DataFrame(rows).to_csv(path, index=False, encoding="utf-8-sig")


def _sync(tmp_path, rows, run_id):
    salida = tmp_path / "consolidado.csv"
    return salida, sincronizar_consolidado_autoritativo(
        str(salida), pd.DataFrame(rows), run_id=run_id
    )


def test_id_reporte_is_stable_when_mutable_values_change():
    base = _row(valor=100.0)
    revisada = dict(base, valor=999.0, timestamp="2030-01-01", fuente="otra")

    assert generar_id_reporte(base) == generar_id_reporte(revisada)


def test_repeated_execution_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rows = [_row(metrica=MET_MONTO, valor=100.0), _row(metrica=MET_CREDITOS, valor=1.0)]

    salida, _sync1 = _sync(tmp_path, rows, "run1")
    _salida, sync2 = _sync(tmp_path, rows, "run2")
    result = pd.read_csv(salida)

    assert len(result) == 2
    assert not result["id_reporte"].duplicated().any()
    assert sync2["periodos"][0]["registros_agregados"] == 0
    assert sync2["periodos"][0]["registros_modificados"] == 0
    assert sync2["periodos"][0]["registros_eliminados"] == 0


def test_existing_period_corrections_replace_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    _write(salida, [_row(metrica=MET_MONTO, valor=100.0), _row(metrica=MET_CREDITOS, valor=1.0)])

    sync = sincronizar_consolidado_autoritativo(
        salida,
        pd.DataFrame([_row(metrica=MET_MONTO, valor=250.0), _row(metrica=MET_CREDITOS, valor=3.0)]),
        run_id="correccion",
    )
    result = pd.read_csv(salida)

    assert sorted(result["valor"].tolist()) == [3.0, 250.0]
    assert sync["periodos"][0]["registros_modificados"] == 2
    assert sync["periodos"][0]["diferencia_creditos"] == 2.0
    assert sync["periodos"][0]["diferencia_monto"] == 150.0


def test_new_combinations_are_added_to_existing_period(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    original = _row(producto="Producto A")
    nueva = _row(producto="Producto B", valor=75.0)
    _write(salida, [original])

    sync = sincronizar_consolidado_autoritativo(
        salida, pd.DataFrame([original, nueva]), run_id="nueva_combinacion"
    )
    result = pd.read_csv(salida)

    assert set(result["producto"]) == {"Producto A", "Producto B"}
    assert sync["periodos"][0]["registros_agregados"] == 1


def test_removed_combinations_disappear_from_consolidated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    conservada = _row(producto="Producto A")
    eliminada = _row(producto="Producto B")
    _write(salida, [conservada, eliminada])

    sync = sincronizar_consolidado_autoritativo(
        salida, pd.DataFrame([conservada]), run_id="eliminacion"
    )
    result = pd.read_csv(salida)

    assert result["producto"].tolist() == ["Producto A"]
    assert sync["periodos"][0]["registros_eliminados"] == 1


def test_duplicate_historical_rows_are_sanitized_in_replaced_period(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    primera = _row(valor=100.0)
    duplicada = dict(primera, valor=25.0)
    autoritativa = _row(valor=125.0)
    _write(salida, [primera, duplicada])

    sync = sincronizar_consolidado_autoritativo(
        salida, pd.DataFrame([autoritativa]), run_id="sanea_duplicados"
    )
    result = pd.read_csv(salida)

    assert len(result) == 1
    assert result.loc[0, "valor"] == 125.0
    assert sync["periodos"][0]["registros_eliminados"] == 1
    assert not result["id_reporte"].duplicated().any()


def test_new_month_is_incorporated_without_changing_previous_month(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    enero = _row(mes=1, valor=100.0)
    febrero = _row(mes=2, valor=200.0)
    _write(salida, [enero])

    sync = sincronizar_consolidado_autoritativo(
        salida, pd.DataFrame([febrero]), run_id="mes_nuevo"
    )
    result = pd.read_csv(salida).sort_values("mes")

    assert result["mes"].tolist() == [1, 2]
    assert result["valor"].tolist() == [100.0, 200.0]
    assert sync["periodos"][0]["registros_anteriores"] == 0
    assert sync["periodos"][0]["registros_agregados"] == 1


def test_replace_failure_preserves_original_and_backup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    original = _row(valor=100.0)
    _write(salida, [original])
    contenido_original = salida.read_bytes()

    def fail_replace(*args, **kwargs):
        raise OSError("fallo simulado durante replace")

    monkeypatch.setattr(sii_excel_etl.os, "replace", fail_replace)

    with pytest.raises(OSError, match="fallo simulado"):
        sincronizar_consolidado_autoritativo(
            salida, pd.DataFrame([_row(valor=999.0)]), run_id="fallo"
        )

    assert salida.read_bytes() == contenido_original
    assert len(list((tmp_path / "respaldo").glob("consolidado_backup_fallo.csv"))) == 1
    assert not list(tmp_path.glob(".consolidado_*.tmp"))


def test_critical_validation_aborts_on_duplicate_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    salida = tmp_path / "consolidado.csv"
    duplicada = _row()

    with pytest.raises(ValueError, match="duplicad"):
        sincronizar_consolidado_autoritativo(
            salida, pd.DataFrame([duplicada, duplicada]), run_id="duplicados"
        )

    assert not salida.exists()
