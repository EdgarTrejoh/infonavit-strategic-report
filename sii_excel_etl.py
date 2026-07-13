"""
ETL de archivos SII INFONAVIT.

Convierte archivos Excel SII a un CSV consolidado usado por el pipeline de
analisis y visualizaciones.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

import pandas as pd

import config

logger = logging.getLogger(__name__)

ESTADOS_MX = {
    "Aguascalientes": 1,
    "Baja California": 2,
    "Baja California Sur": 3,
    "Campeche": 4,
    "Coahuila": 5,
    "Colima": 6,
    "Chiapas": 7,
    "Chihuahua": 8,
    "Ciudad de Mexico": 9,
    "Ciudad de México": 9,
    "Durango": 10,
    "Guanajuato": 11,
    "Guerrero": 12,
    "Hidalgo": 13,
    "Jalisco": 14,
    "Estado de Mexico": 15,
    "Estado de México": 15,
    "Michoacan": 16,
    "Michoacán": 16,
    "Morelos": 17,
    "Nayarit": 18,
    "Nuevo Leon": 19,
    "Nuevo León": 19,
    "Oaxaca": 20,
    "Puebla": 21,
    "Queretaro": 22,
    "Querétaro": 22,
    "Quintana Roo": 23,
    "San Luis Potosi": 24,
    "San Luis Potosí": 24,
    "Sinaloa": 25,
    "Sonora": 26,
    "Tabasco": 27,
    "Tamaulipas": 28,
    "Tlaxcala": 29,
    "Veracruz": 30,
    "Yucatan": 31,
    "Yucatán": 31,
    "Zacatecas": 32,
}

MAPA_LIMPIEZA_DEFAULT = {
    "CDMX": "Ciudad de México",
    "Ciudad de Mexico": "Ciudad de México",
    "Mexico": "Estado de México",
    "México": "Estado de México",
    "Edo. de Mexico": "Estado de México",
    "Edo. de México": "Estado de México",
    "Distrito Federal": "Ciudad de México",
    "Estado de Mexico": "Estado de México",
}

MESES_MAP = {
    "Enero": 1,
    "Febrero": 2,
    "Marzo": 3,
    "Abril": 4,
    "Mayo": 5,
    "Junio": 6,
    "Julio": 7,
    "Agosto": 8,
    "Septiembre": 9,
    "Octubre": 10,
    "Noviembre": 11,
    "Diciembre": 12,
}


def normalizar_estado(nombre):
    """Limpia el nombre del estado y aplica sinonimos conocidos."""
    if pd.isna(nombre):
        return None
    nombre_limpio = str(nombre).strip()
    mapa_limpieza = getattr(config, "ESTADO_ALIASES", None) or MAPA_LIMPIEZA_DEFAULT
    return mapa_limpieza.get(nombre_limpio, nombre_limpio)


def generar_id_reporte(row):
    """Crea una llave estable usando solo periodo y dimensiones inmutables."""
    dimensiones = ("anio", "mes", "estado", "linea", "producto", "metrica")
    valores = []
    for dimension in dimensiones:
        valor = row[dimension]
        if pd.isna(valor):
            raise ValueError(f"No se puede generar id_reporte: {dimension} es nulo.")
        if dimension == "anio":
            valor = int(float(valor))
        elif dimension in ("mes", "estado"):
            valor = float(valor)
        valores.append(str(valor).strip())
    cadena = "_".join(valores)
    return hashlib.md5(cadena.encode()).hexdigest()


COLUMNAS_OBLIGATORIAS = [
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


def _texto_normalizado(valor):
    texto = unicodedata.normalize("NFKD", str(valor).lower())
    return "".join(char for char in texto if not unicodedata.combining(char))


def _tipo_metrica(metrica):
    texto = _texto_normalizado(metrica)
    if "numero de creditos" in texto:
        return "creditos"
    if "monto" in texto:
        return "monto"
    return None


def _validar_dataframe_consolidado(df, contexto, require_unique_id=True):
    errores = []
    faltantes = [col for col in COLUMNAS_OBLIGATORIAS if col not in df.columns]
    if faltantes:
        raise ValueError(f"Validacion critica ({contexto}): faltan columnas {faltantes}.")

    for col in COLUMNAS_OBLIGATORIAS:
        invalidos = df[col].isna()
        if df[col].dtype == object:
            invalidos = invalidos | (df[col].astype(str).str.strip() == "")
        if invalidos.any():
            errores.append(f"{col}: {int(invalidos.sum())} nulos/vacios")

    duplicados = int(df.duplicated(subset=["id_reporte"], keep=False).sum())
    if duplicados and require_unique_id:
        errores.append(f"id_reporte: {duplicados} filas duplicadas")

    anios = pd.to_numeric(df["anio"], errors="coerce")
    meses = pd.to_numeric(df["mes"], errors="coerce")
    estados = pd.to_numeric(df["estado"], errors="coerce")
    valores = pd.to_numeric(df["valor"], errors="coerce")
    if anios.isna().any() or (anios <= 0).any():
        errores.append("anio contiene valores invalidos")
    if meses.isna().any() or (~meses.between(1, 12)).any():
        errores.append("mes contiene valores fuera de 1-12")
    if estados.isna().any():
        errores.append("estado contiene valores no numericos")
    if valores.isna().any():
        errores.append("valor contiene valores no numericos")

    if not errores:
        ids_esperados = df.apply(generar_id_reporte, axis=1)
        ids_actuales = df["id_reporte"].astype(str)
        ids_inestables = int((ids_actuales != ids_esperados).sum())
        if ids_inestables:
            errores.append(
                f"id_reporte: {ids_inestables} claves no corresponden a periodo y dimensiones"
            )

    if errores:
        raise ValueError(f"Validacion critica ({contexto}): " + "; ".join(errores) + ".")


def _filtrar_periodos(df, periodos):
    if df.empty or periodos.empty:
        return df.iloc[0:0].copy()
    marcado = df.merge(periodos.assign(_periodo=True), on=["anio", "mes"], how="left")
    return marcado[marcado["_periodo"].notna()].drop(columns=["_periodo"])


def _resumen_metricas_por_periodo(df):
    if df.empty:
        return {}
    trabajo = df.copy()
    trabajo["_tipo_metrica"] = trabajo["metrica"].map(_tipo_metrica)
    trabajo["valor"] = pd.to_numeric(trabajo["valor"], errors="coerce").fillna(0.0)
    resumen = {}
    for (anio, mes), grupo in trabajo.groupby(["anio", "mes"]):
        resumen[(int(anio), int(mes))] = {
            "creditos": float(grupo.loc[grupo["_tipo_metrica"] == "creditos", "valor"].sum()),
            "monto": float(grupo.loc[grupo["_tipo_metrica"] == "monto", "valor"].sum()),
        }
    return resumen


def _crear_reporte_sincronizacion(historico_periodos, nuevos):
    metricas_anteriores = _resumen_metricas_por_periodo(historico_periodos)
    metricas_nuevas = _resumen_metricas_por_periodo(nuevos)
    periodos = nuevos[["anio", "mes"]].drop_duplicates().sort_values(["anio", "mes"])
    columnas_mutables = ["valor", "periodicidad", "fuente"]
    reporte = []

    for periodo in periodos.itertuples(index=False):
        anio, mes = int(periodo.anio), int(periodo.mes)
        anteriores = historico_periodos[
            (historico_periodos["anio"] == anio) & (historico_periodos["mes"] == mes)
        ].copy()
        actuales = nuevos[(nuevos["anio"] == anio) & (nuevos["mes"] == mes)].copy()
        ids_anteriores = set(anteriores["id_reporte"].astype(str))
        ids_actuales = set(actuales["id_reporte"].astype(str))
        comunes = ids_anteriores & ids_actuales
        modificados = 0
        if comunes:
            antes_idx = anteriores.set_index("id_reporte")
            nuevo_idx = actuales.set_index("id_reporte")
            for id_reporte in comunes:
                antes = antes_idx.loc[id_reporte, columnas_mutables]
                despues = nuevo_idx.loc[id_reporte, columnas_mutables]
                if any(str(antes[col]) != str(despues[col]) for col in columnas_mutables):
                    modificados += 1

        antes_metricas = metricas_anteriores.get((anio, mes), {"creditos": 0.0, "monto": 0.0})
        nuevas_metricas = metricas_nuevas.get((anio, mes), {"creditos": 0.0, "monto": 0.0})
        reporte.append(
            {
                "anio": anio,
                "mes": mes,
                "registros_anteriores": len(anteriores),
                "registros_nuevos": len(actuales),
                "registros_agregados": len(actuales) - len(comunes),
                "registros_modificados": modificados,
                "registros_eliminados": len(anteriores) - len(comunes),
                "diferencia_creditos": nuevas_metricas["creditos"] - antes_metricas["creditos"],
                "diferencia_monto": nuevas_metricas["monto"] - antes_metricas["monto"],
            }
        )
    return reporte


def _validar_reconciliacion(historico, nuevos, final, periodos):
    finales_periodo = _filtrar_periodos(final, periodos).sort_values("id_reporte").reset_index(drop=True)
    nuevos_ordenados = nuevos.sort_values("id_reporte").reset_index(drop=True)
    columnas_comparacion = [col for col in COLUMNAS_OBLIGATORIAS if col != "timestamp"]
    try:
        pd.testing.assert_frame_equal(
            finales_periodo[columnas_comparacion],
            nuevos_ordenados[columnas_comparacion],
            check_dtype=False,
            check_like=False,
        )
    except AssertionError as exc:
        raise ValueError(
            "Validacion critica (reconciliacion): los periodos finales no coinciden con la fuente autoritativa."
        ) from exc

    historico_periodos = _filtrar_periodos(historico, periodos)
    if len(final) != len(historico) - len(historico_periodos) + len(nuevos):
        raise ValueError("Validacion critica (reconciliacion): conteo final inconsistente.")

    esperado_metricas = _resumen_metricas_por_periodo(nuevos)
    final_metricas = _resumen_metricas_por_periodo(finales_periodo)
    if set(esperado_metricas) != set(final_metricas):
        raise ValueError("Validacion critica (reconciliacion): faltan periodos en el resultado final.")
    for periodo, esperado in esperado_metricas.items():
        observado = final_metricas[periodo]
        if (
            abs(esperado["creditos"] - observado["creditos"]) > 1e-9
            or abs(esperado["monto"] - observado["monto"]) > 0.01
        ):
            raise ValueError(
                "Validacion critica (reconciliacion): créditos o montos finales "
                f"no coinciden para el periodo {periodo}."
            )


def _escribir_csv_atomico(df, archivo_salida, run_id):
    salida = Path(archivo_salida)
    salida.parent.mkdir(parents=True, exist_ok=True)
    temporal = None
    respaldo = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tmp", prefix=f".{salida.stem}_", dir=salida.parent, delete=False
        ) as temp_file:
            temporal = Path(temp_file.name)
        df.to_csv(temporal, index=False, encoding="utf-8-sig")
        with temporal.open("a", encoding="utf-8") as temp_file:
            temp_file.flush()
            os.fsync(temp_file.fileno())

        verificacion = pd.read_csv(temporal, low_memory=False)
        _validar_dataframe_consolidado(verificacion, "archivo temporal")
        if len(verificacion) != len(df):
            raise ValueError("Validacion critica (archivo temporal): el conteo escrito no coincide.")

        if salida.exists():
            carpeta_respaldo = salida.parent / "respaldo"
            carpeta_respaldo.mkdir(parents=True, exist_ok=True)
            respaldo = carpeta_respaldo / f"{salida.stem}_backup_{run_id}{salida.suffix}"
            shutil.copy2(salida, respaldo)

        os.replace(temporal, salida)
        temporal = None
        return str(respaldo) if respaldo else None
    finally:
        if temporal and temporal.exists():
            temporal.unlink()


def _guardar_reporte_sincronizacion(reporte, run_id):
    runs_dir = Path("logs") / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    path_reporte = runs_dir / f"sync_{run_id}.csv"
    pd.DataFrame(reporte).to_csv(path_reporte, index=False, encoding="utf-8-sig")
    logger.info("Reporte de sincronizacion generado: %s", path_reporte)
    return str(path_reporte)


def sincronizar_consolidado_autoritativo(archivo_salida, df_nuevo, run_id=None):
    """Reemplaza de forma autoritativa los periodos presentes en ``df_nuevo``."""
    run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    nuevos = df_nuevo.copy()
    _validar_dataframe_consolidado(nuevos, "fuente procesada")
    nuevos["anio"] = pd.to_numeric(nuevos["anio"], errors="raise").astype(int)
    nuevos["mes"] = pd.to_numeric(nuevos["mes"], errors="raise").astype(int)
    periodos = nuevos[["anio", "mes"]].drop_duplicates()

    if os.path.exists(archivo_salida):
        historico = pd.read_csv(archivo_salida, low_memory=False)
        _validar_dataframe_consolidado(historico, "historico", require_unique_id=False)
        historico["anio"] = pd.to_numeric(historico["anio"], errors="raise").astype(int)
        historico["mes"] = pd.to_numeric(historico["mes"], errors="raise").astype(int)
    else:
        historico = pd.DataFrame(columns=nuevos.columns)

    historico_periodos = _filtrar_periodos(historico, periodos)
    reporte = _crear_reporte_sincronizacion(historico_periodos, nuevos)
    historico_sin_periodos = historico.merge(
        periodos.assign(_reemplazar=True), on=["anio", "mes"], how="left"
    )
    historico_sin_periodos = historico_sin_periodos[
        historico_sin_periodos["_reemplazar"].isna()
    ].drop(columns=["_reemplazar"])
    final = pd.concat([historico_sin_periodos, nuevos], ignore_index=True)

    _validar_dataframe_consolidado(final, "consolidado final")
    _validar_reconciliacion(historico, nuevos, final, periodos)
    respaldo = _escribir_csv_atomico(final, archivo_salida, run_id)
    reporte_path = _guardar_reporte_sincronizacion(reporte, run_id)
    return {"periodos": reporte, "respaldo": respaldo, "reporte": reporte_path}


def _validar_archivo_excel_sii(ruta_archivo):
    nombre_archivo = os.path.basename(ruta_archivo)
    anio_match = re.search(r"SII_(\d{4})", nombre_archivo)
    if not anio_match:
        raise ValueError(
            f"No se pudo detectar el anio en el nombre del archivo '{nombre_archivo}'. "
            "Usa el patron SII_YYYY."
        )

    if not nombre_archivo.lower().endswith((".xlsx", ".xls")):
        raise ValueError(f"El archivo '{nombre_archivo}' no es .xls o .xlsx.")

    return int(anio_match.group(1))


def procesar_archivo_sii(ruta_archivo):
    anio = _validar_archivo_excel_sii(ruta_archivo)

    df_raw = pd.read_excel(ruta_archivo, header=None)
    if df_raw.shape[0] < 4 or df_raw.shape[1] < 4:
        raise ValueError("El archivo Excel no tiene la estructura minima esperada.")

    header_rows = df_raw.iloc[0:3].copy()
    header_rows.iloc[0] = header_rows.iloc[0].ffill()
    header_rows.iloc[1] = header_rows.iloc[1].ffill()

    data = df_raw.iloc[3:].copy()
    data[0] = data[0].ffill().apply(normalizar_estado)

    registros_largos = []

    for col_idx in range(3, df_raw.shape[1]):
        linea = header_rows.iloc[0, col_idx]
        producto = header_rows.iloc[1, col_idx]
        metrica = header_rows.iloc[2, col_idx]

        if "Totales" in str(linea) or pd.isna(metrica):
            continue

        temp_df = data[[0, 1, col_idx]].copy()
        temp_df.columns = ["estado_nombre", "mes_nombre", "valor"]
        temp_df["linea"] = linea
        temp_df["producto"] = producto
        temp_df["metrica"] = metrica
        registros_largos.append(temp_df)

    if not registros_largos:
        raise ValueError("No se encontraron columnas de metricas procesables en el Excel.")

    df_final = pd.concat(registros_largos, ignore_index=True)
    df_final["anio"] = anio
    df_final["estado"] = df_final["estado_nombre"].map(ESTADOS_MX)
    df_final["mes"] = df_final["mes_nombre"].map(MESES_MAP)
    df_final = df_final.dropna(subset=["estado", "mes", "valor"])
    df_final["valor"] = pd.to_numeric(df_final["valor"], errors="coerce").fillna(0)
    dimensiones = ["anio", "estado", "mes", "linea", "producto", "metrica"]
    df_final = df_final.groupby(dimensiones, as_index=False, dropna=False)["valor"].sum()
    df_final["periodicidad"] = "mensual"
    df_final["fuente"] = "INFONAVIT_SII"
    df_final["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    df_final["id_reporte"] = df_final.apply(generar_id_reporte, axis=1)

    cols_orden = [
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
    return df_final[cols_orden]


def _crear_manifest(run_id):
    started_at = datetime.now().isoformat(timespec="seconds")
    return {
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": None,
        "files": [],
    }


def _guardar_manifest(manifest):
    runs_dir = os.path.join("logs", "runs")
    os.makedirs(runs_dir, exist_ok=True)
    manifest["finished_at"] = datetime.now().isoformat(timespec="seconds")
    path_manifest = os.path.join(runs_dir, f"run_{manifest['run_id']}.json")
    with open(path_manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    logger.info("Manifest ETL generado: %s", path_manifest)
    return path_manifest


def _registrar_manifest(manifest, source_file, work_file, status, message="", error_type=None, destination=None):
    manifest["files"].append(
        {
            "source_file": source_file,
            "work_file": work_file,
            "status": status,
            "message": message,
            "error_type": error_type,
            "destination": destination,
        }
    )


def _copiar_archivo_operativo(ruta_origen, carpeta_destino, run_id):
    os.makedirs(carpeta_destino, exist_ok=True)
    base = os.path.basename(ruta_origen)
    stem, ext = os.path.splitext(base)
    destino = os.path.join(carpeta_destino, f"{stem}_{run_id}{ext}")
    shutil.copy2(ruta_origen, destino)
    return destino


def procesar_archivo_sii_operativo(
    ruta_archivo,
    run_id,
    manifest,
    usar_zona_trabajo=True,
    ruta_work="datos_work",
    ruta_procesados="datos_procesados",
    ruta_error="datos_error",
    copiar_procesados=False,
):
    source_file = os.path.abspath(ruta_archivo)
    work_file = None

    try:
        if usar_zona_trabajo:
            work_file = _copiar_archivo_operativo(source_file, ruta_work, run_id)
            logger.info("Copia de trabajo creada: %s", work_file)
            ruta_proceso = work_file
        else:
            ruta_proceso = source_file

        df_temp = procesar_archivo_sii(ruta_proceso)

        destination = None
        if copiar_procesados:
            destination = _copiar_archivo_operativo(source_file, ruta_procesados, run_id)
            logger.info("Copia de archivo procesado creada: %s", destination)

        _registrar_manifest(
            manifest,
            source_file=source_file,
            work_file=work_file,
            status="ok",
            message="Archivo procesado correctamente.",
            destination=destination,
        )
        return df_temp
    except Exception as e:
        destination = None
        try:
            ruta_error_origen = work_file if work_file else source_file
            destination = _copiar_archivo_operativo(ruta_error_origen, ruta_error, run_id)
            logger.info("Copia de archivo con error creada: %s", destination)
        except Exception as copy_error:
            logger.exception("No se pudo copiar archivo con error: %s", copy_error)

        _registrar_manifest(
            manifest,
            source_file=source_file,
            work_file=work_file,
            status="error",
            message=str(e),
            error_type=type(e).__name__,
            destination=destination,
        )
        logger.exception("Error procesando %s: %s", source_file, e)
        return None


def ejecutar_concentrado(
    path_origen,
    archivo_salida="SII_concentrado_v3.csv",
    mover_procesados=False,
    usar_zona_trabajo=True,
    ruta_work="datos_work",
    ruta_procesados="datos_procesados",
    ruta_error="datos_error",
):
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest = _crear_manifest(run_id)
    os.makedirs(ruta_work, exist_ok=True)
    os.makedirs(ruta_procesados, exist_ok=True)
    os.makedirs(ruta_error, exist_ok=True)
    os.makedirs(os.path.join("logs", "runs"), exist_ok=True)

    archivos = [
        f
        for f in os.listdir(path_origen)
        if f.lower().endswith((".xlsx", ".xls")) and not f.startswith("~$")
    ]
    archivos_csv = [f for f in os.listdir(path_origen) if f.lower().endswith(".csv")]

    if not archivos:
        logger.warning("No se encontraron archivos .xls o .xlsx en la carpeta de entrada: %s", path_origen)
        if archivos_csv:
            logger.warning(
                "Se encontraron CSVs en la carpeta (%s), pero no se procesan automaticamente "
                "cuando archivo_entrada apunta a una carpeta. Configura archivo_entrada con "
                "la ruta exacta del CSV si deseas usarlo directamente.",
                ", ".join(archivos_csv),
            )
            for csv_file in archivos_csv:
                _registrar_manifest(
                    manifest,
                    source_file=os.path.abspath(os.path.join(path_origen, csv_file)),
                    work_file=None,
                    status="skipped",
                    message="CSV detectado en carpeta; no se procesa automaticamente como entrada de carpeta.",
                )

    bloques_procesados = []
    archivos_exitosos = []

    for f in archivos:
        ruta_completa = os.path.join(path_origen, f)
        logger.info("Procesando: %s", f)

        df_temp = procesar_archivo_sii_operativo(
            ruta_completa,
            run_id=run_id,
            manifest=manifest,
            usar_zona_trabajo=usar_zona_trabajo,
            ruta_work=ruta_work,
            ruta_procesados=ruta_procesados,
            ruta_error=ruta_error,
            copiar_procesados=mover_procesados,
        )
        if df_temp is None:
            continue

        bloques_procesados.append(df_temp)
        logger.info("-> %s registros procesados para sincronizacion autoritativa.", len(df_temp))

        archivos_exitosos.append(f)

    if bloques_procesados:
        nuevos = pd.concat(bloques_procesados, ignore_index=True)
        try:
            resultado = sincronizar_consolidado_autoritativo(
                archivo_salida, nuevos, run_id=run_id
            )
            manifest["synchronization"] = resultado["periodos"]
            manifest["backup_file"] = resultado["respaldo"]
            manifest["synchronization_report"] = resultado["reporte"]
            logger.info("Archivo '%s' sincronizado exitosamente.", archivo_salida)
        except Exception as exc:
            manifest["synchronization_error"] = str(exc)
            _guardar_manifest(manifest)
            raise
    else:
        logger.info("No hubo archivos Excel procesados para sincronizar.")

    if not mover_procesados:
        if archivos_exitosos:
            logger.info("Movimiento de archivos procesados deshabilitado por configuracion.")
        _guardar_manifest(manifest)
        return manifest.get("synchronization", [])

    _guardar_manifest(manifest)
    return manifest.get("synchronization", [])


def ejecutar_archivo_excel(
    ruta_archivo,
    mover_procesados=False,
    usar_zona_trabajo=True,
    ruta_work="datos_work",
    ruta_procesados="datos_procesados",
    ruta_error="datos_error",
):
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest = _crear_manifest(run_id)
    os.makedirs(ruta_work, exist_ok=True)
    os.makedirs(ruta_procesados, exist_ok=True)
    os.makedirs(ruta_error, exist_ok=True)
    os.makedirs(os.path.join("logs", "runs"), exist_ok=True)

    df_temp = procesar_archivo_sii_operativo(
        ruta_archivo,
        run_id=run_id,
        manifest=manifest,
        usar_zona_trabajo=usar_zona_trabajo,
        ruta_work=ruta_work,
        ruta_procesados=ruta_procesados,
        ruta_error=ruta_error,
        copiar_procesados=mover_procesados,
    )
    _guardar_manifest(manifest)
    if df_temp is None:
        raise ValueError(f"No se pudo procesar el archivo Excel: {ruta_archivo}")
    return df_temp


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s - %(message)s")
    carpeta_archivos = "./datos_entrada"
    archivo_salida = "SII_concentrado_v3.csv"

    logger.info("Iniciando proceso de consolidacion...")
    ejecutar_concentrado(carpeta_archivos, archivo_salida)
    logger.info("Proceso terminado.")
