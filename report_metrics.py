from __future__ import annotations

import math
from typing import Any

import pandas as pd


def _prepare_period_df(df: pd.DataFrame) -> pd.DataFrame:
    required_any = {"fecha"} | {"anio", "mes"}
    if "fecha" not in df.columns and not {"anio", "mes"}.issubset(df.columns):
        raise ValueError(f"El DataFrame debe incluir 'fecha' o 'anio' y 'mes': {required_any}")
    if "Monto" not in df.columns:
        raise ValueError("El DataFrame debe incluir la columna 'Monto'.")

    out = df.copy()
    if "fecha" in out.columns:
        fecha = pd.to_datetime(out["fecha"], errors="coerce")
        out["_anio"] = fecha.dt.year
        out["_mes"] = fecha.dt.month
    else:
        out["_anio"] = pd.to_numeric(out["anio"], errors="coerce")
        out["_mes"] = pd.to_numeric(out["mes"], errors="coerce")

    out["_monto"] = pd.to_numeric(out["Monto"], errors="coerce").fillna(0.0)
    out = out.dropna(subset=["_anio", "_mes"]).copy()
    out["_anio"] = out["_anio"].astype(int)
    out["_mes"] = out["_mes"].astype(int)
    return out[(out["_mes"] >= 1) & (out["_mes"] <= 12)].copy()


def _detect_month_limit(df: pd.DataFrame, current_year: int, month_limit: int | None) -> int:
    if month_limit is not None:
        if month_limit < 1 or month_limit > 12:
            raise ValueError("month_limit debe estar entre 1 y 12.")
        return int(month_limit)

    months = df.loc[df["_anio"] == current_year, "_mes"]
    if months.empty:
        return 12
    return int(months.max())


def _filter_ytd(df: pd.DataFrame, year: int, month_limit: int) -> pd.DataFrame:
    return df[(df["_anio"] == year) & (df["_mes"] <= month_limit)].copy()


def _safe_pct(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return ((current - previous) / previous) * 100


def _safe_share(value: float, total: float) -> float:
    if total == 0:
        return 0.0
    return (value / total) * 100


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_json_safe(v) for v in value]
    if pd.isna(value):
        return None
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _records(df: pd.DataFrame) -> list[dict[str, Any]]:
    return _json_safe(df.to_dict(orient="records"))


def compute_ytd_acumulado(
    df: pd.DataFrame,
    current_year: int,
    previous_year: int,
    month_limit: int | None = None,
) -> dict[str, Any]:
    data = _prepare_period_df(df)
    months_used = _detect_month_limit(data, current_year, month_limit)

    current_amount = float(_filter_ytd(data, current_year, months_used)["_monto"].sum())
    previous_amount = float(_filter_ytd(data, previous_year, months_used)["_monto"].sum())

    return _json_safe(
        {
            "monto_actual": current_amount,
            "monto_previo": previous_amount,
            "diferencia_abs": current_amount - previous_amount,
            "variacion_pct": _safe_pct(current_amount, previous_amount),
            "month_limit": months_used,
            "meses_usados": list(range(1, months_used + 1)),
        }
    )


def compute_yoy_comparable(
    df: pd.DataFrame,
    current_year: int,
    previous_year: int,
    month_limit: int | None = None,
) -> dict[str, Any]:
    summary = compute_ytd_acumulado(df, current_year, previous_year, month_limit)
    return _json_safe(
        {
            "current_year": current_year,
            "previous_year": previous_year,
            "month_limit": summary["month_limit"],
            "meses_usados": summary["meses_usados"],
            "comparability": "YTD comparable",
            "monto_actual": summary["monto_actual"],
            "monto_previo": summary["monto_previo"],
            "diferencia_abs": summary["diferencia_abs"],
            "variacion_pct": summary["variacion_pct"],
        }
    )


def compute_mix_producto_linea(
    df: pd.DataFrame,
    year: int,
    month_limit: int | None = None,
) -> list[dict[str, Any]]:
    data = _prepare_period_df(df)
    months_used = _detect_month_limit(data, year, month_limit)
    filtered = _filter_ytd(data, year, months_used)

    required = {"linea", "producto"}
    missing = required - set(filtered.columns)
    if missing:
        raise ValueError(f"Faltan columnas requeridas: {sorted(missing)}")

    grouped = (
        filtered.groupby(["linea", "producto"], as_index=False)["_monto"]
        .sum()
        .rename(columns={"_monto": "monto"})
        .sort_values("monto", ascending=False)
        .reset_index(drop=True)
    )
    total = float(grouped["monto"].sum()) if not grouped.empty else 0.0
    grouped["share"] = grouped["monto"].map(lambda value: _safe_share(float(value), total))
    grouped["ranking"] = range(1, len(grouped) + 1)
    return _records(grouped)


def compute_pareto_lineas(
    df: pd.DataFrame,
    year: int,
    month_limit: int | None = None,
) -> list[dict[str, Any]]:
    data = _prepare_period_df(df)
    months_used = _detect_month_limit(data, year, month_limit)
    filtered = _filter_ytd(data, year, months_used)
    if "linea" not in filtered.columns:
        raise ValueError("Falta columna requerida: 'linea'.")

    grouped = (
        filtered.groupby("linea", as_index=False)["_monto"]
        .sum()
        .rename(columns={"_monto": "monto"})
        .sort_values("monto", ascending=False)
        .reset_index(drop=True)
    )
    total = float(grouped["monto"].sum()) if not grouped.empty else 0.0
    grouped["share"] = grouped["monto"].map(lambda value: _safe_share(float(value), total))
    grouped["share_acumulado"] = grouped["share"].cumsum()
    grouped["ranking"] = range(1, len(grouped) + 1)
    grouped["concentracion_principal"] = grouped["share_acumulado"] <= 80
    if not grouped.empty:
        first_above_80 = grouped.index[grouped["share_acumulado"] >= 80]
        if len(first_above_80) > 0:
            grouped.loc[first_above_80[0], "concentracion_principal"] = True
    return _records(grouped)


def compute_ranking_estatal(
    df: pd.DataFrame,
    year: int,
    month_limit: int | None = None,
    top_n: int = 10,
) -> list[dict[str, Any]]:
    data = _prepare_period_df(df)
    months_used = _detect_month_limit(data, year, month_limit)
    filtered = _filter_ytd(data, year, months_used)

    state_col = "nombre_estado" if "nombre_estado" in filtered.columns else "estado"
    if state_col not in filtered.columns:
        raise ValueError("Falta columna requerida: 'nombre_estado' o 'estado'.")

    grouped = (
        filtered.groupby(state_col, as_index=False)["_monto"]
        .sum()
        .rename(columns={state_col: "estado", "_monto": "monto"})
        .sort_values("monto", ascending=False)
        .head(top_n)
        .reset_index(drop=True)
    )
    total = float(filtered["_monto"].sum()) if not filtered.empty else 0.0
    grouped["share"] = grouped["monto"].map(lambda value: _safe_share(float(value), total))
    grouped["ranking"] = range(1, len(grouped) + 1)
    return _records(grouped)


def build_ai_context(
    df: pd.DataFrame,
    current_year: int,
    previous_year: int,
    month_limit: int | None = None,
) -> dict[str, Any]:
    data = _prepare_period_df(df)
    months_used = _detect_month_limit(data, current_year, month_limit)
    summary = compute_ytd_acumulado(data, current_year, previous_year, months_used)
    yoy = compute_yoy_comparable(data, current_year, previous_year, months_used)
    mix = compute_mix_producto_linea(data, current_year, months_used)
    pareto = compute_pareto_lineas(data, current_year, months_used)
    ranking_estatal = compute_ranking_estatal(data, current_year, months_used)

    warnings = []
    previous_months = set(data.loc[data["_anio"] == previous_year, "_mes"].tolist())
    current_months = set(data.loc[data["_anio"] == current_year, "_mes"].tolist())
    expected_months = set(range(1, months_used + 1))
    if not expected_months.issubset(current_months):
        warnings.append("El anio actual no contiene todos los meses esperados para la ventana comparable.")
    if not expected_months.issubset(previous_months):
        warnings.append("El anio previo no contiene todos los meses esperados para la ventana comparable.")
    if months_used < 12:
        warnings.append("Comparacion YTD: no compara anios completos.")

    leader = mix[0] if mix else {}
    state_leader = ranking_estatal[0] if ranking_estatal else {}

    context = {
        "periodo": {
            "current_year": current_year,
            "previous_year": previous_year,
            "month_limit": months_used,
            "comparability": "YTD comparable",
        },
        "summary": {
            "monto_actual": summary["monto_actual"],
            "monto_previo": summary["monto_previo"],
            "diferencia_abs": summary["diferencia_abs"],
            "variacion_pct": summary["variacion_pct"],
        },
        "yoy_comparable": yoy,
        "drivers": {
            "linea_lider": leader.get("linea"),
            "producto_lider": leader.get("producto"),
            "estado_lider": state_leader.get("estado"),
        },
        "pareto_lineas": pareto,
        "ranking_estatal": ranking_estatal,
        "warnings": warnings,
    }
    return _json_safe(context)


# ---------------------------------------------------------------------------
# Corte temporal, quiebre de mezcla y tickets (plan 24 páginas, dic-2026)
#
# Decisión técnica: esta lógica vive en report_metrics.py y NO en el ETL.
# El ETL (etl.py / sii_excel_etl.py) es ingesta y contrato de datos: su salida
# debe seguir siendo el dato tal como lo publicó el SII, sin anotaciones
# analíticas. El quiebre de mezcla y el corte son interpretaciones del
# reporte (qué mes es comparable, qué línea se desplomó, qué ticket titular),
# igual que el YTD comparable y el Pareto que ya viven aquí como funciones
# puras y testeables. Así, API/mini-reporte y PDF comparten la misma regla y
# ningún dato se excluye ni se altera: solo se anota.
# ---------------------------------------------------------------------------

MESES_ES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]

# Cobertura estatal mínima para considerar un mes "completo y validado".
# El cubo SII trae las 32 entidades; se toleran hasta 2 ausencias por
# combinaciones sin operación, pero no una carga parcial.
MIN_ENTIDADES_MES_COMPLETO = 30


def detectar_corte(df: pd.DataFrame, anio: int) -> dict[str, Any]:
    """Distingue el mes máximo del dataset del último periodo completo.

    - ``mes_maximo``: el mes más reciente presente en el dataset para
      ``anio`` (puede ser una carga parcial en curso).
    - ``ultimo_mes_completo``: el mayor mes ``m`` tal que enero..``m`` están
      todos presentes de forma consecutiva, cada mes con monto y créditos
      mayores que cero y, si el dataset trae entidad, cobertura de al menos
      ``MIN_ENTIDADES_MES_COMPLETO`` entidades distintas en ese mes.

    El reporte debe titular y comparar contra ``ultimo_mes_completo``; si
    ``mes_maximo`` es mayor, ese mes existe pero aún no es comparable y la
    nota de corte debe decirlo.
    """
    data = _prepare_period_df(df)
    del_anio = data[data["_anio"] == anio].copy()
    if del_anio.empty:
        return _json_safe({
            "anio": anio,
            "mes_maximo": None,
            "ultimo_mes_completo": None,
            "meses_presentes": [],
            "hay_mes_parcial": False,
        })

    meses_presentes = sorted(int(m) for m in del_anio["_mes"].unique())
    mes_maximo = max(meses_presentes)

    creditos_col = "Num_Creditos" if "Num_Creditos" in del_anio.columns else None
    entidad_col = (
        "nombre_estado" if "nombre_estado" in del_anio.columns
        else "estado" if "estado" in del_anio.columns
        else None
    )

    ultimo_completo: int | None = None
    for mes in range(1, mes_maximo + 1):
        del_mes = del_anio[del_anio["_mes"] == mes]
        if del_mes.empty:
            break
        if float(del_mes["_monto"].sum()) <= 0:
            break
        if creditos_col and float(
            pd.to_numeric(del_mes[creditos_col], errors="coerce").fillna(0).sum()
        ) <= 0:
            break
        if entidad_col:
            entidades = {
                str(e) for e in del_mes[entidad_col].dropna().unique()
                if "Desconocido" not in str(e) and str(e) != "Nacional"
            }
            if len(entidades) < MIN_ENTIDADES_MES_COMPLETO:
                break
        ultimo_completo = mes

    return _json_safe({
        "anio": anio,
        "mes_maximo": mes_maximo,
        "ultimo_mes_completo": ultimo_completo,
        "meses_presentes": meses_presentes,
        "hay_mes_parcial": bool(
            ultimo_completo is not None and mes_maximo > ultimo_completo
        ),
    })


def detectar_quiebres_mezcla(
    df: pd.DataFrame,
    anio: int,
    umbral_share_creditos: float = 0.20,
    umbral_caida: float = 0.50,
    ventana_meses: int = 3,
) -> list[dict[str, Any]]:
    """Detecta quiebres de mezcla: una línea grande que se desploma un mes.

    Regla del plan: si una línea con más de ``umbral_share_creditos`` de los
    créditos del periodo cae más de ``umbral_caida`` contra su promedio de
    los ``ventana_meses`` meses previos, ese mes se anota (trama + pie corto
    + línea en el Resumen Ejecutivo). El dato NO se excluye ni se marca
    parcial: es real (p. ej. la suspensión de Mejoravit el 27-oct-2026).
    La regla se apaga sola cuando la línea vuelve a rango.
    """
    if "linea" not in df.columns or "Num_Creditos" not in df.columns:
        raise ValueError("Se requieren columnas 'linea' y 'Num_Creditos'.")
    data = _prepare_period_df(df)
    del_anio = data[data["_anio"] == anio].copy()
    if del_anio.empty:
        return []
    del_anio["_creditos"] = pd.to_numeric(
        del_anio["Num_Creditos"], errors="coerce"
    ).fillna(0.0)

    total_creditos = float(del_anio["_creditos"].sum())
    if total_creditos <= 0:
        return []

    mensual = (
        del_anio.groupby(["linea", "_mes"], as_index=False)["_creditos"].sum()
    )
    quiebres: list[dict[str, Any]] = []
    for linea, grupo in mensual.groupby("linea"):
        share = float(grupo["_creditos"].sum()) / total_creditos
        if share <= umbral_share_creditos:
            continue
        serie = grupo.set_index("_mes")["_creditos"].reindex(range(1, 13))
        for mes in range(ventana_meses + 1, 13):
            previos = serie.loc[mes - ventana_meses: mes - 1]
            actual = serie.loc[mes]
            if previos.isna().any() or pd.isna(actual):
                continue
            promedio_previo = float(previos.mean())
            if promedio_previo <= 0:
                continue
            caida = 1.0 - float(actual) / promedio_previo
            if caida > umbral_caida:
                quiebres.append({
                    "linea": str(linea),
                    "anio": anio,
                    "mes": int(mes),
                    "creditos_mes": float(actual),
                    "promedio_meses_previos": promedio_previo,
                    "promedio_enero_a_mes_previo": float(serie.loc[1:mes - 1].mean()),
                    "caida_pct": caida * 100,
                    "share_creditos_pct": share * 100,
                })
    return _json_safe(quiebres)


def compute_tickets(
    df: pd.DataFrame,
    anio: int,
    mes_limite: int | None = None,
) -> dict[str, Any]:
    """Dos tickets, no uno: vivienda Línea II (titular) y total (secundario).

    El ticket total mezcla Mejoravit (ticket chico, casi la mitad de los
    créditos) con vivienda; Mejoravit lo suaviza por volumen. El titular
    para precio de vivienda y capacidad de compra es el de Línea II
    vivienda; el total se publica rotulado como serie de mezcla.
    """
    if "Num_Creditos" not in df.columns:
        raise ValueError("Se requiere la columna 'Num_Creditos'.")
    data = _prepare_period_df(df)
    if mes_limite is None:
        corte = detectar_corte(df, anio)
        mes_limite = corte["ultimo_mes_completo"] or corte["mes_maximo"] or 12
    del_periodo = data[
        (data["_anio"] == anio) & (data["_mes"] <= mes_limite)
    ].copy()
    del_periodo["_creditos"] = pd.to_numeric(
        del_periodo["Num_Creditos"], errors="coerce"
    ).fillna(0.0)

    def _ticket(sub: pd.DataFrame) -> dict[str, Any]:
        creditos = float(sub["_creditos"].sum())
        monto = float(sub["_monto"].sum())
        return {
            "creditos": creditos,
            "monto": monto,
            "ticket": (monto / creditos) if creditos > 0 else None,
        }

    linea_txt = del_periodo.get(
        "linea", pd.Series("", index=del_periodo.index)
    ).astype(str)
    es_vivienda_l2 = linea_txt.str.contains("Línea II", na=False) & (
        linea_txt.str.contains("vivienda", case=False, na=False)
    )
    es_mejoravit = linea_txt.str.contains("Línea IV", na=False)

    return _json_safe({
        "anio": anio,
        "mes_limite": int(mes_limite),
        "total": _ticket(del_periodo),
        "vivienda_linea_ii": _ticket(del_periodo[es_vivienda_l2]),
        "mejoravit_linea_iv": _ticket(del_periodo[es_mejoravit]),
    })


def build_notas_corte(
    corte: dict[str, Any],
    quiebres: list[dict[str, Any]],
    fecha_consulta: str | None = None,
) -> dict[str, str]:
    """Textos de portada, nota metodológica y pie corto según el corte real.

    La referencia a la suspensión de Mejoravit (27-oct-2026) solo se incluye
    cuando el quiebre detectado es efectivamente Línea IV en octubre de
    2026; en cualquier otro periodo la nota describe el quiebre genérico.
    """
    anio = corte.get("anio")
    mes_completo = corte.get("ultimo_mes_completo")
    mes_maximo = corte.get("mes_maximo")
    if not mes_completo:
        return {"portada": "", "metodologica": "", "pie": ""}

    mes_nombre = MESES_ES[mes_completo - 1]
    consulta = f", consulta del {fecha_consulta}" if fecha_consulta else ""
    portada = (
        f"Corte de información: enero–{mes_nombre} de {anio} "
        f"(SII Infonavit{consulta}). Comparaciones contra el mismo "
        f"periodo del año anterior."
    )
    if corte.get("hay_mes_parcial") and mes_maximo:
        portada += (
            f" El dataset ya contiene {MESES_ES[mes_maximo - 1]}, pero ese "
            f"mes aún no es un periodo completo y validado; no se usa en "
            f"las comparaciones."
        )

    metodologica = (
        f"Nota metodológica. Elaborado con datos del Sistema de "
        f"Información Infonavit (SII), cubo de Indicadores de "
        f"Otorgamiento de Crédito{consulta}. El año {anio} cubre enero a "
        f"{mes_nombre}; los meses posteriores aún no se publican como "
        f"periodo completo y validado en el cubo. Todas las comparaciones "
        f"anuales son contra el mismo periodo (enero–{mes_nombre}) del "
        f"año previo. Montos en pesos corrientes; \"mil M\" = miles de "
        f"millones de pesos."
    )

    pie = ""
    for quiebre in quiebres:
        q_mes = MESES_ES[int(quiebre["mes"]) - 1]
        creditos = int(round(quiebre["creditos_mes"]))
        promedio = int(round(quiebre.get("promedio_enero_a_mes_previo") or quiebre["promedio_meses_previos"]))
        if (
            anio == 2026
            and int(quiebre["mes"]) == 10
            and "Línea IV" in str(quiebre["linea"])
        ):
            portada += (
                " Mejoravit fue suspendido el 27 de octubre de 2026; "
                "ver nota metodológica."
            )
            metodologica += (
                f" En octubre de 2026 el cubo registra solo "
                f"{creditos:,} créditos de Línea IV: Mejoramientos "
                f"(Mejoravit), contra un promedio de {promedio:,} "
                f"mensuales de enero a septiembre, por la suspensión "
                f"temporal y preventiva del programa Mejoravit a partir "
                f"del 27 de octubre de 2026, sin fecha de reactivación "
                f"al cierre de este reporte. En consecuencia, el ticket "
                f"promedio de octubre, la variación mensual de ese mes y "
                f"el mix de productos de octubre no son comparables con "
                f"meses previos; las cifras acumuladas de Línea IV "
                f"reflejan el programa detenido."
            )
            pie = (
                f"Octubre 2026: Mejoravit suspendido desde el 27-oct "
                f"({creditos:,} créditos vs. ~{promedio:,}/mes ene–sep); "
                f"ticket elevado por efecto de mezcla."
            )
        else:
            metodologica += (
                f" En {q_mes} de {anio}, {quiebre['linea']} registra "
                f"{creditos:,} créditos contra un promedio de "
                f"{promedio:,} en los tres meses previos (quiebre de "
                f"mezcla); el ticket y el mix de ese mes no son "
                f"comparables con meses previos sin esta advertencia."
            )
            pie = (
                f"{q_mes.capitalize()} {anio}: quiebre de mezcla en "
                f"{quiebre['linea']} ({creditos:,} créditos vs. "
                f"~{promedio:,}/mes previos); ticket afectado por mezcla."
            )
    return {"portada": portada, "metodologica": metodologica, "pie": pie}
