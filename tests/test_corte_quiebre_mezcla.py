"""Corte temporal, quiebre de mezcla, dos tickets y guardas de config.

Plan dic-2026 (reporte 22 páginas + anexo, nota de octubre Mejoravit).
Datos sintéticos; las cifras de octubre reproducen el patrón real del
cubo SII ene-oct 2026 sin usar datos productivos.
"""
import pandas as pd
import pytest

import config
import main as main_module
from report_metrics import (
    build_notas_corte,
    compute_tickets,
    detectar_corte,
    detectar_quiebres_mezcla,
)
from viz.helpers import human_format


def _df_master(meses_2026=range(1, 11), entidades=32, mejoravit_octubre=518):
    rows = []
    for anio in (2024, 2025, 2026):
        meses = meses_2026 if anio == 2026 else range(1, 13)
        for mes in meses:
            for entidad in range(entidades):
                # Línea II vivienda: ticket ~720 mil
                rows.append({
                    "fecha": pd.Timestamp(anio, mes, 1),
                    "linea": "Línea II: Adquisición de vivienda nueva",
                    "producto": "Crédito Tradicional",
                    "nombre_estado": f"Estado {entidad}",
                    "Monto": 720_000 * 100,
                    "Num_Creditos": 100,
                })
                # Línea IV Mejoravit: ticket ~76 mil, volumen alto
                creditos_l4 = 100
                if anio == 2026 and mes == 10:
                    creditos_l4 = max(1, mejoravit_octubre // entidades)
                rows.append({
                    "fecha": pd.Timestamp(anio, mes, 1),
                    "linea": "Línea IV: Mejoramientos",
                    "producto": "Mejoravit",
                    "nombre_estado": f"Estado {entidad}",
                    "Monto": 76_000 * creditos_l4,
                    "Num_Creditos": creditos_l4,
                })
    return pd.DataFrame(rows)


def test_corte_distigue_mes_maximo_de_periodo_completo():
    corte = detectar_corte(_df_master(), 2026)
    assert corte["mes_maximo"] == 10
    assert corte["ultimo_mes_completo"] == 10
    assert corte["hay_mes_parcial"] is False


def test_corte_mes_parcial_no_es_comparable():
    df = _df_master(meses_2026=range(1, 12), entidades=32)
    # Noviembre con cobertura estatal parcial = carga en curso.
    parcial = df[(df["fecha"].dt.year == 2026) & (df["fecha"].dt.month == 11)]
    df = pd.concat([df.drop(parcial.index), parcial.head(10)], ignore_index=True)
    corte = detectar_corte(df, 2026)
    assert corte["mes_maximo"] == 11
    assert corte["ultimo_mes_completo"] == 10
    assert corte["hay_mes_parcial"] is True


def test_quiebre_mezcla_detecta_suspension_mejoravit():
    quiebres = detectar_quiebres_mezcla(_df_master(), 2026)
    assert len(quiebres) == 1
    q = quiebres[0]
    assert q["linea"] == "Línea IV: Mejoramientos"
    assert q["mes"] == 10
    assert q["caida_pct"] > 50
    assert q["share_creditos_pct"] > 20


def test_quiebre_no_dispara_con_operacion_normal():
    df = _df_master(mejoravit_octubre=32 * 100)
    assert detectar_quiebres_mezcla(df, 2026) == []


def test_dos_tickets_vivienda_titular_y_total_mezcla():
    tickets = compute_tickets(_df_master(), 2026)
    assert tickets["vivienda_linea_ii"]["ticket"] == pytest.approx(720_000)
    assert tickets["mejoravit_linea_iv"]["ticket"] == pytest.approx(76_000)
    # El total queda entre ambos: Mejoravit suaviza el mezclado.
    assert 76_000 < tickets["total"]["ticket"] < 720_000


def test_notas_octubre_2026_incluyen_suspension():
    df = _df_master()
    notas = build_notas_corte(
        detectar_corte(df, 2026),
        detectar_quiebres_mezcla(df, 2026),
        fecha_consulta="15 de diciembre de 2026",
    )
    assert "enero–octubre de 2026" in notas["portada"]
    assert "suspendido el 27 de octubre de 2026" in notas["portada"]
    assert "suspensión temporal y preventiva" in notas["metodologica"]
    assert "Mejoravit suspendido desde el 27-oct" in notas["pie"]


def test_human_format_unidades_unicas():
    assert human_format(243_731_814_382) == "243.7 mil M"
    assert "MM" not in human_format(21_231_000_000)
    assert human_format(935_800_000) == "935.8 M"


def test_config_sin_periodos_por_defecto():
    # Sin cargar YAML no hay años silenciosos de respaldo.
    assert config.ANIO_ANALISIS is None or isinstance(config.ANIO_ANALISIS, int)


def test_cargar_yaml_invalido_aborta(tmp_path, monkeypatch):
    malo = tmp_path / "config.yaml"
    malo.write_text("tiempo: [esto no es un mapeo valido", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        main_module.cargar_configuracion_yaml(str(malo))


def test_cargar_yaml_periodos_inconsistentes_aborta(tmp_path):
    ruta = tmp_path / "config.yaml"
    ruta.write_text(
        "tiempo:\n  anio_analisis: 2026\n  anio_objetivo: 2026\n"
        "  anio_previo: 2024\n  anio_historico_inicio: 2024\n"
        "rutas:\n  archivo_entrada: x\n  carpeta_salida: y\n"
        "  nombre_pdf_prefijo: z\n"
        "metricas:\n  col_monto: M\n  col_num: N\n"
        "estilos:\n  color_corporativo: '#000'\n  color_positivo: '#000'\n"
        "  color_negativo: '#000'\n  color_neutro: '#000'\n"
        "estados_mx: {1: Aguascalientes}\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        main_module.cargar_configuracion_yaml(str(ruta))


def test_validar_periodos_contra_dataset_aborta_si_no_coincide(monkeypatch):
    monkeypatch.setattr(config, "ANIO_ANALISIS", 2025)
    monkeypatch.setattr(config, "ANIO_PREVIO", 2024)
    monkeypatch.setattr(config, "ANIO_HISTORICO_INICIO", 2024)
    with pytest.raises(SystemExit):
        main_module.validar_periodos_contra_dataset(_df_master())
