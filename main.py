# ==========================================
# MÓDULO 06 — main.py
# Orquestador del Reporte Estratégico
# ==========================================

import os
import sys
import logging
import yaml
import warnings
import pandas as pd
from datetime import datetime
from pathlib import Path
from matplotlib.backends.backend_pdf import PdfPages
import matplotlib.pyplot as plt

# Importamos los módulos del proyecto
import config
import etl
import report_metrics
import viz
from migrate_csv_to_pg import migrate
from database import health_check
from retention import apply_retention_policy

LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"


def configurar_logging(log_file=None):
    """Configura logging para consola y, opcionalmente, archivo por corrida."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    if log_file:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)


configurar_logging()
logger = logging.getLogger(__name__)

# Ignorar advertencias no críticas
warnings.filterwarnings("ignore", category=UserWarning, module=r"matplotlib\..*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"matplotlib\..*")

def _abortar_config(mensaje):
    logger.error("Configuración inválida: %s", mensaje)
    raise SystemExit(f"Configuración inválida: {mensaje}")


def cargar_configuracion_yaml(ruta_yaml="config.yaml"):
    """Lee config.yaml e inyecta variables en config.py.

    Falla ruidosa: si el YAML falta, no parsea o trae periodos inválidos,
    aborta. Nunca se generan reportes con años por defecto silenciosos
    (config.py ya no trae periodos de respaldo).
    """
    if not os.path.exists(ruta_yaml):
        _abortar_config(f"no se encontró {ruta_yaml}")

    try:
        with open(ruta_yaml, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as exc:
        _abortar_config(f"no se pudo leer {ruta_yaml}: {exc}")

    if not isinstance(data, dict):
        _abortar_config(f"{ruta_yaml} no contiene un mapeo YAML válido")

    for seccion in ("tiempo", "rutas", "metricas", "estilos", "estados_mx"):
        if seccion not in data:
            _abortar_config(f"falta la sección '{seccion}' en {ruta_yaml}")

    tiempo = data["tiempo"] or {}
    periodos = {}
    for clave in ("anio_analisis", "anio_objetivo", "anio_previo",
                  "anio_historico_inicio"):
        valor = tiempo.get(clave)
        if not isinstance(valor, int) or isinstance(valor, bool):
            _abortar_config(
                f"tiempo.{clave} debe ser un año entero en {ruta_yaml}; "
                f"se recibió {valor!r}"
            )
        periodos[clave] = valor
    if periodos["anio_previo"] != periodos["anio_analisis"] - 1:
        _abortar_config("tiempo.anio_previo debe ser anio_analisis - 1")
    if periodos["anio_objetivo"] < periodos["anio_analisis"]:
        _abortar_config("tiempo.anio_objetivo no puede ser menor que anio_analisis")
    if periodos["anio_historico_inicio"] > periodos["anio_previo"]:
        _abortar_config("tiempo.anio_historico_inicio debe ser <= anio_previo")

    # Inyección de variables
    config.ANIO_ANALISIS = periodos["anio_analisis"]
    config.ANIO_OBJETIVO = periodos["anio_objetivo"]
    config.ANIO_PREVIO = periodos["anio_previo"]
    config.ANIO_HISTORICO_INICIO = periodos["anio_historico_inicio"]
    config.FECHA_INICIO_ANIO_ANALISIS = f"{config.ANIO_ANALISIS}-01-01"
    config.FECHA_INICIO_FILTROS = f"{config.ANIO_HISTORICO_INICIO}-01-01"

    config.FILE_INPUT = data["rutas"]["archivo_entrada"]
    config.OUTDIR = Path(data["rutas"]["carpeta_salida"])
    config.PDF_NAME_PREFIX = data["rutas"]["nombre_pdf_prefijo"]
    config.OUTDIR.mkdir(parents=True, exist_ok=True)

    logs_dir = Path("logs")
    logs_dir.mkdir(parents=True, exist_ok=True)
    config.LOG_FILE = logs_dir / f"reporte_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    configurar_logging(config.LOG_FILE)
    logger.info("Cargando configuración...")
    logger.info("Log de ejecucion: %s", config.LOG_FILE)

    config.MET_MONTO = data["metricas"]["col_monto"]
    config.MET_NUM = data["metricas"]["col_num"]

    database_conf = data.get("database", {})
    config.DATABASE_ENABLED = bool(database_conf.get("enabled", False))
    config.DATABASE_FAIL_ON_ERROR = bool(database_conf.get("fail_on_error", False))
    config.DATABASE_HEALTH_CHECK = bool(database_conf.get("health_check", True))

    etl_conf = data.get("etl", {})
    config.ETL_MOVER_PROCESADOS = bool(etl_conf.get("mover_procesados", False))
    config.ETL_USAR_ZONA_TRABAJO = bool(etl_conf.get("usar_zona_trabajo", True))
    config.ETL_RUTA_WORK = etl_conf.get("ruta_work", "datos_work")
    config.ETL_RUTA_PROCESADOS = etl_conf.get("ruta_procesados", "datos_procesados")
    config.ETL_RUTA_ERROR = etl_conf.get("ruta_error", "datos_error")
    for etl_dir in (config.ETL_RUTA_WORK, config.ETL_RUTA_PROCESADOS, config.ETL_RUTA_ERROR):
        Path(etl_dir).mkdir(parents=True, exist_ok=True)

    pdf_conf = data.get("pdf", {})
    config.PDF_FIGURE_SCALE = float(pdf_conf.get("figure_scale", 0.78))

    retention_conf = data.get("retention", {})
    config.RETENTION_ENABLED = bool(retention_conf.get("enabled", False))
    config.RETENTION_DRY_RUN = bool(retention_conf.get("dry_run", True))
    config.RETENTION_MAX_AGE_DAYS = retention_conf.get(
        "max_age_days",
        {
            "datos_work": 7,
            "datos_error": 30,
            "datos_procesados": 90,
            "logs": 30,
            "manifests": 90,
        },
    )

    estilos = data["estilos"]
    config.COLOR_INFONAVIT = estilos["color_corporativo"]
    config.COLOR_POS = estilos["color_positivo"]
    config.COLOR_NEG = estilos["color_negativo"]
    config.COLOR_NEUTRO = estilos["color_neutro"]

    config.ESTADOS_MX = data["estados_mx"]


def validar_periodos_contra_dataset(df_master):
    """El año de análisis debe ser el año máximo del dataset.

    Si config.yaml quedó en un año anterior (o el insumo es de otro año),
    aborta antes de generar el PDF en vez de publicar periodos incorrectos.
    """
    if df_master is None or df_master.empty:
        _abortar_config("dataset vacío tras el ETL; no se genera reporte")
    anios = sorted(df_master["fecha"].dt.year.unique().tolist())
    if config.ANIO_ANALISIS != max(anios):
        _abortar_config(
            f"anio_analisis={config.ANIO_ANALISIS} no coincide con el año "
            f"máximo del dataset ({max(anios)}; años presentes: {anios}). "
            f"Actualiza config.yaml o el insumo."
        )
    for requerido in (config.ANIO_PREVIO, config.ANIO_HISTORICO_INICIO):
        if requerido not in anios:
            _abortar_config(
                f"el dataset no contiene el año requerido {requerido} "
                f"(años presentes: {anios})"
            )


def main():
    logger.info("=== INICIANDO REPORTE ESTRATÉGICO (ORDEN PERSONALIZADO) ===")

    # 1. Configuración
    cargar_configuracion_yaml()

    # 2. ETL
    manager = etl.DataManager()
    try:
        manager.run_etl()
    except Exception as e:
        logger.error(f"Error en ETL: {e}", exc_info=True)
        return

    # 3. Sincronización PostgreSQL
    if config.DATABASE_ENABLED:
        logger.info("Sincronizando histórico consolidado con PostgreSQL...")
        input_path = Path(str(config.FILE_INPUT))
        csv_path = input_path if input_path.suffix.lower() == ".csv" else Path("SII_concentrado_v3.csv")

        db_available = True
        if config.DATABASE_HEALTH_CHECK:
            db_available, db_message = health_check()
            if db_available:
                logger.info(db_message)
            else:
                logger.error(db_message)

        migration_ok = False
        if db_available:
            migration_ok = migrate(csv_path=str(csv_path))

        if not migration_ok:
            msg = "Error en sincronización PostgreSQL."
            if config.DATABASE_FAIL_ON_ERROR:
                logger.error("%s El reporte no será generado.", msg)
                return
            logger.warning("%s Se continuará con la generación del PDF.", msg)
    else:
        logger.info("Sincronización PostgreSQL deshabilitada por configuración.")

    # 4. Validación de periodos y contexto de corte / quiebre de mezcla
    #    La regla vive en report_metrics.py (interpretación del reporte),
    #    no en el ETL (ingesta y contrato): el dato no se altera, se anota.
    validar_periodos_contra_dataset(manager.df_master)
    corte = report_metrics.detectar_corte(manager.df_master, config.ANIO_ANALISIS)
    quiebres = report_metrics.detectar_quiebres_mezcla(
        manager.df_master, config.ANIO_ANALISIS
    )
    notas = report_metrics.build_notas_corte(
        corte, quiebres,
        fecha_consulta=(
            f"{datetime.now().day} de "
            f"{report_metrics.MESES_ES[datetime.now().month - 1]} de "
            f"{datetime.now().year}"
        ),
    )
    config.CORTE = corte
    config.QUIEBRES_MEZCLA = quiebres
    config.NOTA_PORTADA = notas["portada"]
    config.NOTA_METODOLOGICA = notas["metodologica"]
    config.PIE_QUIEBRE_MEZCLA = notas["pie"]
    logger.info(
        "Corte: mes máximo=%s, último periodo completo=%s, quiebres=%s",
        corte["mes_maximo"], corte["ultimo_mes_completo"], quiebres,
    )

    # 5. PDF Global (nombre con corte: ..._2026-10.pdf)
    mes_corte = corte["ultimo_mes_completo"] or corte["mes_maximo"] or 12
    nombre_pdf = f"{config.PDF_NAME_PREFIX}_{config.ANIO_ANALISIS}-{mes_corte:02d}.pdf"
    ruta_pdf = config.OUTDIR / nombre_pdf

    with PdfPages(ruta_pdf) as pdf:
        config.PDF_REPORT = pdf

        # Portada (p1, con línea de corte automática)
        viz.crear_portada_pdf()

        plt.style.use('seaborn-v0_8-whitegrid')
        plt.rcParams['font.family'] = 'sans-serif'
        plt.rcParams['font.sans-serif'] = ['Arial', 'DejaVu Sans', 'Liberation Sans']

        logger.info("Generando visualizaciones en secuencia...")

        # =========================================================
        # CUERPO DEL REPORTE: 22 páginas (plan dic-2026)
        # Una lectura por pregunta; duplicados a anexo o corte.
        # Cortes definitivos: 08 ciclos (duplica 28), 20 conquista
        # (duplica 13), 18 pareto estados proyección (duplica 05),
        # 21 elasticidad y 14 matriz full (duplican 07), 10 heatmap
        # MoM (ruido mensual; queda 10b en anexo).
        # =========================================================

        # p2 Resumen Ejecutivo (antes p34) con nota metodológica
        viz.plot_22_reporte_ejecutivo(manager.df_master, config.ANIO_ANALISIS)

        # p3 Colocación Acumulada Anual (carrera)
        anios_carrera = list(range(config.ANIO_HISTORICO_INICIO, config.ANIO_OBJETIVO + 1))
        viz.plot_09_carrera_anual(manager.df_global, anios_carrera)

        # p4 Pareto por Líneas
        viz.plot_26_pareto_lineas(manager.df_master, config.ANIO_ANALISIS)

        # p5 Variación Anual YoY por Línea
        viz.plot_24_yoy_por_linea(manager.df_master, config.ANIO_ANALISIS)

        # p6 Indicador de Variación mensual (con pie/trama de quiebre)
        viz.plot_06_crecimiento_yoy(manager.df_global)

        # p7 Face to Face (oculta meses actuales vacíos)
        viz.plot_28_face_to_face(manager.df_raw_monto, [config.ANIO_PREVIO, config.ANIO_ANALISIS])

        # p8 Evolución de la Colocación por Línea (share apilado)
        viz.plot_13_share(manager.df_raw_monto)

        # p9 Mezcla de Productos mensual (con pie de quiebre)
        viz.plot_04_mix_productos(manager.df_master, config.ANIO_ANALISIS)

        # p10 Ticket Promedio por Línea
        viz.plot_11_ticket_real_linea(manager.df_linea_mensual)

        # p11 Ticket: vivienda Línea II titular + total secundario
        viz.plot_03_ticket_nacional(manager.df_global, manager.df_master)

        # p12 Volatilidad y Estabilidad
        viz.plot_29_distribucion_volatilidad_yoy(manager.df_master, config.ANIO_ANALISIS)

        # p13 Pareto de Estados (único)
        viz.plot_05_pareto_estados(manager.df_master, config.ANIO_ANALISIS)

        # p14 Top 10 Estados: Volumen vs Monto
        viz.plot_16_top10_estados_proyeccion(manager.df_master, config.ANIO_ANALISIS)

        # p15 Matriz de Posicionamiento Estatal
        viz.plot_41_matriz_crecimiento_estados(manager.df_master, config.ANIO_OBJETIVO, periodo=3)

        # p16-p18 L2 Vivienda: monto/créditos, share, ticket
        df_l2 = manager.df_master[
            (manager.df_master["Linea_Estrategica"] == "Línea II: Adquisición") &
            (manager.df_master["fecha"].dt.year == config.ANIO_ANALISIS)
        ]
        df_l2_viv = df_l2[df_l2["Subtipo_Adquisicion"] == "Vivienda"].copy()
        if not df_l2_viv.empty:
            grp_l2 = df_l2_viv.groupby("producto", as_index=False).agg({"Monto":"sum", "Num_Creditos":"sum"})
            grp_l2 = grp_l2[grp_l2["Num_Creditos"]>0]
            grp_l2["Ticket"] = grp_l2["Monto"]/grp_l2["Num_Creditos"]
            grp_l2 = grp_l2.sort_values("Monto", ascending=False)
            viz.plot_generico_monto_vs_creditos(grp_l2, config.ANIO_ANALISIS, "L2 Vivienda", "23")
            viz.plot_generico_share(grp_l2, config.ANIO_ANALISIS, "L2 Vivienda", "25")
            viz.plot_generico_ticket(grp_l2, config.ANIO_ANALISIS, "L2 Vivienda", "27")

        # p19 Matriz Estratégica Volumen vs Ticket (única de productos)
        viz.plot_07_matriz_bcg(manager.df_master, config.ANIO_ANALISIS)

        # p20 CAGR por Línea
        viz.plot_40_cagr_productos(manager.df_master, config.ANIO_OBJETIVO, periodo=3)

        # p21 Análisis Línea III (forense de ticket)
        if manager.linea_ticket_max:
            viz.plot_12_analysis_forense(manager.df_linea_mensual)

        # p22 Línea III: estados volumen vs ticket
        viz.plot_17_scatter_estado_ticket_proyeccion(manager.df_master, config.ANIO_ANALISIS)

        # =========================================================
        # ANEXO (sigue generándose, no compite en el cuerpo)
        # =========================================================

        # Histórico largo monto y créditos (con pie de quiebre en 02)
        viz.plot_01_monto_nacional(manager.df_global)
        viz.plot_02_volumen_nacional(manager.df_global)

        # % Participación por Producto
        viz.plot_19_share_lineas(manager.df_master, config.ANIO_ANALISIS)

        # Top Estados de la línea principal en monto
        top_linea_name = manager.df_master[manager.df_master["fecha"].dt.year == config.ANIO_ANALISIS]\
            .groupby("linea")["Monto"].sum().idxmax()
        viz.plot_15_top_estados(manager.df_master, top_linea_name, config.ANIO_ANALISIS)

        # Radiografía CDMX (plantilla de anexo por estado)
        viz.plot_35_deep_dive_cdmx(manager.df_master, config.ANIO_ANALISIS, "Ciudad de México")

        # Línea II vivienda vs terreno
        viz.plot_30_cierre_lineaII_vivienda_vs_terreno(df_l2, config.ANIO_ANALISIS)

        # Drill-down top 2 líneas (detalle detrás de p16-p18)
        top_2_lineas = manager.df_master[manager.df_master["fecha"].dt.year == config.ANIO_ANALISIS]\
            .groupby("linea")["Monto"].sum().nlargest(2).index.tolist()
        for i, linea_nom in enumerate(top_2_lineas):
            grafica_base = 31 + (i * 3)
            df_linea = manager.df_master[
                (manager.df_master["linea"] == linea_nom) &
                (manager.df_master["fecha"].dt.year == config.ANIO_ANALISIS)
            ]
            grp = df_linea.groupby("producto", as_index=False).agg({"Monto":"sum", "Num_Creditos":"sum"})
            grp = grp[grp["Num_Creditos"]>0]
            grp["Ticket"] = grp["Monto"]/grp["Num_Creditos"]
            grp = grp.sort_values("Monto", ascending=False)
            viz.plot_generico_monto_vs_creditos(grp, config.ANIO_ANALISIS, linea_nom, str(grafica_base))
            viz.plot_generico_share(grp, config.ANIO_ANALISIS, linea_nom, str(grafica_base + 1))
            viz.plot_generico_ticket(grp, config.ANIO_ANALISIS, linea_nom, str(grafica_base + 2))

        # Mapa de calor de ticket por producto (niveles)
        viz.plot_10b_heatmap_ticket_nivel(manager.df_master)

        logger.info(f"=== REPORTE COMPLETADO ===")
        logger.info(f"PDF generado: {ruta_pdf}")

    apply_retention_policy()

if __name__ == "__main__":
    main()
