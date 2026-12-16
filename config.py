from dataclasses import dataclass
from pathlib import Path
import yaml

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"

with CONFIG_PATH.open("r", encoding="utf-8") as f:
    conf_data = yaml.safe_load(f)

# Esto es vital para que el ETL asigne bien los IDs
ESTADOS_MX = conf_data.get("estados_mx", {})
ESTADO_ALIASES = conf_data.get("estado_aliases", {})

# =============================================================================
# VARIABLES GLOBALES (Placeholders)
# Se definen aquí para evitar errores de 'AttributeError' cuando viz.py
# se importa antes de que main.py cargue el YAML.
# =============================================================================

# 1. Rutas y Archivos (Valores por defecto)
FILE_INPUT = "SII_concentrado_v3.csv"
OUTDIR = Path("salidas_viz_final")
PDF_NAME_PREFIX = "Reporte"
PDF_REPORT = None  # Aquí se guardará el objeto PDFPages
PDF_FIGURE_SCALE = 0.78
LOG_FILE = None

# 2. Configuración de Tiempo
# Sin valores por defecto: los periodos SOLO vienen de config.yaml vía
# main.cargar_configuracion_yaml(). Antes había años 2024/2025 de respaldo
# y una falla de carga del YAML podía generar en silencio un reporte con
# periodos incorrectos; ahora quedan en None y la validación aborta.
ANIO_ANALISIS = None
ANIO_OBJETIVO = None
ANIO_PREVIO = None
ANIO_HISTORICO_INICIO = None
FECHA_INICIO_ANIO_ANALISIS = None
FECHA_INICIO_FILTROS = None

# Contexto de corte/quiebre que main.py inyecta tras el ETL (ver
# report_metrics.detectar_corte / detectar_quiebres_mezcla).
CORTE = None
QUIEBRES_MEZCLA = []
NOTA_PORTADA = ""
NOTA_METODOLOGICA = ""
PIE_QUIEBRE_MEZCLA = ""

# 3. Métricas
MET_MONTO = "Monto de crédito Infonavit"
MET_NUM = "Número de créditos formalizados"

# 3.1 Base de datos
DATABASE_ENABLED = False
DATABASE_FAIL_ON_ERROR = False
DATABASE_HEALTH_CHECK = True

# 3.2 ETL e insumos
ETL_MOVER_PROCESADOS = False
ETL_USAR_ZONA_TRABAJO = True
ETL_RUTA_WORK = "datos_work"
ETL_RUTA_PROCESADOS = "datos_procesados"
ETL_RUTA_ERROR = "datos_error"

# 3.3 Retencion/limpieza operativa
RETENTION_ENABLED = False
RETENTION_DRY_RUN = True
RETENTION_MAX_AGE_DAYS = {
    "datos_work": 7,
    "datos_error": 30,
    "datos_procesados": 90,
    "logs": 30,
    "manifests": 90,
}

# 4. Colores y Estilos (Mapeo doble para compatibilidad)
# Definimos tanto MAYÚSCULAS (estándar Python) como minúsculas (según tu error)
COLOR_INFONAVIT = "#691C32"  # Vino default
color_corporativo = COLOR_INFONAVIT  # Alias para evitar tu error de viz.py

COLOR_POS = "#235B4E"
COLOR_NEG = "#9F2241"
COLOR_NEUTRO = "#6F7271"

# 5. Diccionarios

# =============================================================================
# CLASE DE CONFIGURACIÓN VISUAL (ESTÁTICA)
# =============================================================================
@dataclass(frozen=True)
class VizConfig:
    # -------------------------
    # Unidades / formato
    # -------------------------
    MONEY_UNIT_LABEL: str = "mil M"
    MONEY_UNIT_SCALE: float = 1e9

    # -------------------------
    # Estilo general
    # -------------------------
    FIGSIZE_DEFAULT: tuple = (14, 8)
    DPI: int = 160

    # -------------------------
    # Colores (branding)
    # -------------------------
    # Usamos las variables globales definidas arriba
    COLOR_BARS: str = "#2E86AB"
    COLOR_LINE_RIGHT: str = "#4A4A4A"
    COLOR_GRID: str = "#E6E6E6"
    COLOR_TEXT: str = "#222222"
    COLOR_SPINES: str = "#D0D0D0"
    
    # Variables que utils.py buscaba y no encontraba
    RIGHT_AXIS_TICK_COLOR_MATCH_LINE: bool = True
    RIGHT_AXIS_LABEL_COLOR_MATCH_LINE: bool = True

    # -------------------------
    # Tipografía / tamaños
    # -------------------------
    TITLE_SIZE: int = 16
    LABEL_SIZE: int = 12
    TICK_SIZE: int = 10
