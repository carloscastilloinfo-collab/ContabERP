import csv
import io
import os
from functools import wraps
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb
from flask import Flask, Response, jsonify, request, send_file, session

BASE_DIR = Path(__file__).resolve().parent
app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'development-only-change-this-secret')
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', 'true').lower() == 'true',
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
)

DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')
_DB_INITIALIZED = False

INSS_NOVEDAD_CODES = {
    '1': 'Ingreso / Normal',
    '2': 'Baja',
    '3': 'Cambio de salario',
    '4': 'Incompleto',
    '9': 'Subsidio',
}

# Tabla progresiva IR Rentas del Trabajo - Art. 23 Ley 822 (Renta Neta Anual en C$)
TABLA_IR_LEY_822 = [
    (0.00, 100000.00, 0.00, 0.00, 0.00),
    (100000.01, 200000.00, 0.00, 0.15, 100000.00),
    (200000.01, 350000.00, 15000.00, 0.20, 200000.00),
    (350000.01, 500000.00, 45000.00, 0.25, 350000.00),
    (500000.01, float('inf'), 82500.00, 0.30, 500000.00),
]


def db_connect():
    global _DB_INITIALIZED
    if not DATABASE_URL:
        raise RuntimeError('Falta configurar DATABASE_URL en el entorno del servidor.')
    url = DATABASE_URL.replace('postgres://', 'postgresql://', 1) if DATABASE_URL.startswith('postgres://') else DATABASE_URL
    conn = psycopg.connect(url, connect_timeout=10)
    if not _DB_INITIALIZED:
        try:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS contaberp_state (
                    id SMALLINT PRIMARY KEY CHECK (id = 1),
                    state JSONB NOT NULL,
                    revision BIGINT NOT NULL DEFAULT 1,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            ''')
            conn.execute('ALTER TABLE contaberp_state ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 1')
            conn.commit()
            _DB_INITIALIZED = True
        except Exception:
            conn.close()
            raise
    return conn


def init_db():
    with db_connect() as conn:
        conn.execute('SELECT 1')


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get('contaberp_user'):
            return jsonify(ok=False, error='Sesión vencida. Inicie sesión nuevamente.'), 401
        return fn(*args, **kwargs)
    return wrapped


def _pct(numerador: float, denominador: float) -> float:
    if not denominador:
        return 0.0
    return round((numerador / denominador) * 100.0, 2)


def _ratio(numerador: float, denominador: float, dec: int = 2) -> float | None:
    if not denominador:
        return None
    return round(numerador / denominador, dec)


def calcular_ir_anual_ley_822(renta_neta_anual: float) -> float:
    if renta_neta_anual <= 100000.00:
        return 0.0
    for min_r, max_r, base, tasa, exceso_sobre in TABLA_IR_LEY_822:
        if min_r <= renta_neta_anual <= max_r:
            return round(base + max(0.0, renta_neta_anual - exceso_sobre) * tasa, 2)
    return 0.0


def calcular_linea_planilla(worker: dict, nov: dict | None = None, inss_laboral_pct: float = 7.0, inss_patronal_pct: float = 21.5) -> dict:
    nov = nov or {}
    codigo = str(nov.get('codigo') or worker.get('codigoNovedad') or '1').strip()
    salario_base = float(nov.get('nuevoSalario') if codigo == '3' and nov.get('nuevoSalario') is not None else worker.get('salarioMensual') or 0)
    dias_trabajados = float(nov.get('dias') if codigo in ('2', '4', '9') and nov.get('dias') is not None else 30)
    dias_trabajados = max(0.0, min(30.0, dias_trabajados))

    if codigo == '9':
        dias_subsidio = max(0.0, min(30.0, float(nov.get('diasSubsidio') or dias_trabajados)))
        dias_efectivos = max(0.0, 30.0 - dias_subsidio)
        salario_devengado = round((salario_base / 30.0) * dias_efectivos, 2)
        monto_subsidio_ref = round((salario_base / 30.0) * dias_subsidio * 0.60, 2)
    else:
        salario_devengado = round((salario_base / 30.0) * dias_trabajados, 2)
        monto_subsidio_ref = 0.0

    otros_gravables = float(nov.get('otrosGravables') or 0)
    exentos = float(nov.get('exentos') or 0)
    ingreso_gravable_mes = round(salario_devengado + otros_gravables, 2)

    inss_laboral = round(ingreso_gravable_mes * (inss_laboral_pct / 100.0), 2)
    inss_patronal = round(ingreso_gravable_mes * (inss_patronal_pct / 100.0), 2)

    renta_neta_mensual = max(0.0, ingreso_gravable_mes - inss_laboral)
    renta_neta_anual_proyectada = round(renta_neta_mensual * 12.0, 2)
    ir_anual = calcular_ir_anual_ley_822(renta_neta_anual_proyectada)
    ir_mensual = round(ir_anual / 12.0, 2)

    neto_pagar = round(ingreso_gravable_mes + exentos + monto_subsidio_ref - inss_laboral - ir_mensual, 2)

    return {
        'workerId': worker.get('id'),
        'cedula': worker.get('cedula', ''),
        'inssNumero': worker.get('inssNumero', ''),
        'nombre': worker.get('nombre', ''),
        'tipoCargo': worker.get('tipoCargo', 'Administrativo'),
        'cargo': worker.get('cargo', 'General'),
        'area': worker.get('area', 'Administración'),
        'cuentaGastoSalario': worker.get('cuentaGastoSalario') or f"5101-SAL-{str(worker.get('area') or 'GEN').upper()[:4]}",
        'cuentaGastoInss': worker.get('cuentaGastoInss') or '5102-INSS-PAT',
        'codigoNovedad': codigo,
        'descripcionNovedad': INSS_NOVEDAD_CODES.get(codigo, 'Otro'),
        'dias': dias_trabajados,
        'salarioBase': round(salario_base, 2),
        'salarioDevengado': salario_devengado,
        'otrosGravables': round(otros_gravables, 2),
        'exentos': round(exentos, 2),
        'montoSubsidioRef': monto_subsidio_ref,
        'inssLaboral': inss_laboral,
        'inssPatronal': inss_patronal,
        'rentaNetaAnualProyectada': renta_neta_anual_proyectada,
        'irMensual': ir_mensual,
        'netoPagar': neto_pagar,
    }


def calcular_analisis_financiero(actual: dict, anterior: dict) -> dict:
    act_corr_act = float(actual.get('efectivo', 0)) + float(actual.get('cuentasPorCobrar', 0)) + float(actual.get('inventarios', 0)) + float(actual.get('otrosActivosCorrientes', 0))
    act_nocorr_act = float(actual.get('propiedadPlantaEquipoNeto', 0)) + float(actual.get('otrosActivosNoCorrientes', 0))
    total_activos_act = round(act_corr_act + act_nocorr_act, 2)

    act_corr_ant = float(anterior.get('efectivo', 0)) + float(anterior.get('cuentasPorCobrar', 0)) + float(anterior.get('inventarios', 0)) + float(anterior.get('otrosActivosCorrientes', 0))
    act_nocorr_ant = float(anterior.get('propiedadPlantaEquipoNeto', 0)) + float(anterior.get('otrosActivosNoCorrientes', 0))
    total_activos_ant = round(act_corr_ant + act_nocorr_ant, 2)

    pas_corr_act = float(actual.get('cuentasPorPagar', 0)) + float(actual.get('impuestosPorPagar', 0)) + float(actual.get('obligacionesLaborales', 0)) + float(actual.get('otrosPasivosCorrientes', 0))
    pas_nocorr_act = float(actual.get('deudaLargoPlazo', 0))
    total_pasivos_act = round(pas_corr_act + pas_nocorr_act, 2)

    pas_corr_ant = float(anterior.get('cuentasPorPagar', 0)) + float(anterior.get('impuestosPorPagar', 0)) + float(anterior.get('obligacionesLaborales', 0)) + float(anterior.get('otrosPasivosCorrientes', 0))
    pas_nocorr_ant = float(anterior.get('deudaLargoPlazo', 0))
    total_pasivos_ant = round(pas_corr_ant + pas_nocorr_ant, 2)

    patrimonio_act = round(float(actual.get('capitalSocial', 0)) + float(actual.get('utilidadesAcumuladas', 0)) + float(actual.get('utilidadEjercicio', 0)), 2)
    patrimonio_ant = round(float(anterior.get('capitalSocial', 0)) + float(anterior.get('utilidadesAcumuladas', 0)) + float(anterior.get('utilidadEjercicio', 0)), 2)

    ventas_act = float(actual.get('ventasNetas', 0))
    costo_ventas_act = float(actual.get('costoVentas', 0))
    util_bruta_act = round(ventas_act - costo_ventas_act, 2)
    gastos_op_act = float(actual.get('gastosAdministracion', 0)) + float(actual.get('gastosVentas', 0))
    util_operativa_act = round(util_bruta_act - gastos_op_act, 2)
    gastos_fin_act = float(actual.get('gastosFinancieros', 0))
    util_antes_ir_act = round(util_operativa_act - gastos_fin_act, 2)
    ir_gasto_act = float(actual.get('irGasto', 0))
    util_neta_act = round(util_antes_ir_act - ir_gasto_act, 2)

    ventas_ant = float(anterior.get('ventasNetas', 0))
    costo_ventas_ant = float(anterior.get('costoVentas', 0))
    util_bruta_ant = round(ventas_ant - costo_ventas_ant, 2)
    gastos_op_ant = float(anterior.get('gastosAdministracion', 0)) + float(anterior.get('gastosVentas', 0))
    util_operativa_ant = round(util_bruta_ant - gastos_op_ant, 2)
    gastos_fin_ant = float(anterior.get('gastosFinancieros', 0))
    util_antes_ir_ant = round(util_operativa_ant - gastos_fin_ant, 2)
    ir_gasto_ant = float(anterior.get('irGasto', 0))
    util_neta_ant = round(util_antes_ir_ant - ir_gasto_ant, 2)

    def linea(rubro: str, seccion: str, v_act: float, v_ant: float, base_act: float, base_ant: float, es_subtotal: bool = False) -> dict:
        var_abs = round(v_act - v_ant, 2)
        var_rel = _pct(var_abs, abs(v_ant)) if v_ant else (100.0 if v_act else 0.0)
        return {
            'rubro': rubro,
            'seccion': seccion,
            'esSubtotal': es_subtotal,
            'actual': round(v_act, 2),
            'verticalActualPct': _pct(v_act, base_act),
            'anterior': round(v_ant, 2),
            'verticalAnteriorPct': _pct(v_ant, base_ant),
            'variacionAbs': var_abs,
            'variacionRelPct': var_rel,
        }

    balance_vertical = [
        linea('Efectivo y equivalentes', 'Activo Corriente', float(actual.get('efectivo', 0)), float(anterior.get('efectivo', 0)), total_activos_act, total_activos_ant),
        linea('Cuentas por cobrar clientes', 'Activo Corriente', float(actual.get('cuentasPorCobrar', 0)), float(anterior.get('cuentasPorCobrar', 0)), total_activos_act, total_activos_ant),
        linea('Inventarios', 'Activo Corriente', float(actual.get('inventarios', 0)), float(anterior.get('inventarios', 0)), total_activos_act, total_activos_ant),
        linea('Otros activos corrientes', 'Activo Corriente', float(actual.get('otrosActivosCorrientes', 0)), float(anterior.get('otrosActivosCorrientes', 0)), total_activos_act, total_activos_ant),
        linea('TOTAL ACTIVO CORRIENTE', 'Activo Corriente', act_corr_act, act_corr_ant, total_activos_act, total_activos_ant, True),
        linea('Propiedad, planta y equipo (neto)', 'Activo No Corriente', float(actual.get('propiedadPlantaEquipoNeto', 0)), float(anterior.get('propiedadPlantaEquipoNeto', 0)), total_activos_act, total_activos_ant),
        linea('Otros activos no corrientes', 'Activo No Corriente', float(actual.get('otrosActivosNoCorrientes', 0)), float(anterior.get('otrosActivosNoCorrientes', 0)), total_activos_act, total_activos_ant),
        linea('TOTAL ACTIVO NO CORRIENTE', 'Activo No Corriente', act_nocorr_act, act_nocorr_ant, total_activos_act, total_activos_ant, True),
        linea('TOTAL ACTIVOS', 'Total Activos', total_activos_act, total_activos_ant, total_activos_act, total_activos_ant, True),
        linea('Cuentas por pagar proveedores', 'Pasivo Corriente', float(actual.get('cuentasPorPagar', 0)), float(anterior.get('cuentasPorPagar', 0)), total_activos_act, total_activos_ant),
        linea('Impuestos y retenciones por pagar', 'Pasivo Corriente', float(actual.get('impuestosPorPagar', 0)), float(anterior.get('impuestosPorPagar', 0)), total_activos_act, total_activos_ant),
        linea('Obligaciones laborales e INSS por pagar', 'Pasivo Corriente', float(actual.get('obligacionesLaborales', 0)), float(anterior.get('obligacionesLaborales', 0)), total_activos_act, total_activos_ant),
        linea('Otros pasivos corrientes', 'Pasivo Corriente', float(actual.get('otrosPasivosCorrientes', 0)), float(anterior.get('otrosPasivosCorrientes', 0)), total_activos_act, total_activos_ant),
        linea('TOTAL PASIVO CORRIENTE', 'Pasivo Corriente', pas_corr_act, pas_corr_ant, total_activos_act, total_activos_ant, True),
        linea('Deuda financiera a largo plazo', 'Pasivo No Corriente', pas_nocorr_act, pas_nocorr_ant, total_activos_act, total_activos_ant),
        linea('TOTAL PASIVOS', 'Total Pasivos', total_pasivos_act, total_pasivos_ant, total_activos_act, total_activos_ant, True),
        linea('Capital social', 'Patrimonio', float(actual.get('capitalSocial', 0)), float(anterior.get('capitalSocial', 0)), total_activos_act, total_activos_ant),
        linea('Utilidades acumuladas', 'Patrimonio', float(actual.get('utilidadesAcumuladas', 0)), float(anterior.get('utilidadesAcumuladas', 0)), total_activos_act, total_activos_ant),
        linea('Utilidad del ejercicio', 'Patrimonio', float(actual.get('utilidadEjercicio', 0)), float(anterior.get('utilidadEjercicio', 0)), total_activos_act, total_activos_ant),
        linea('TOTAL PATRIMONIO', 'Patrimonio', patrimonio_act, patrimonio_ant, total_activos_act, total_activos_ant, True),
        linea('TOTAL PASIVO Y PATRIMONIO', 'Ecuación Contable', round(total_pasivos_act + patrimonio_act, 2), round(total_pasivos_ant + patrimonio_ant, 2), total_activos_act, total_activos_ant, True),
    ]

    resultados_vertical = [
        linea('Ventas Netas / Ingresos Operativos', 'Ingresos', ventas_act, ventas_ant, ventas_act, ventas_ant, True),
        linea('(-) Costo de Ventas', 'Costos', costo_ventas_act, costo_ventas_ant, ventas_act, ventas_ant),
        linea('UTILIDAD BRUTA', 'Utilidad Bruta', util_bruta_act, util_bruta_ant, ventas_act, ventas_ant, True),
        linea('(-) Gastos de Administración', 'Gastos Operativos', float(actual.get('gastosAdministracion', 0)), float(anterior.get('gastosAdministracion', 0)), ventas_act, ventas_ant),
        linea('(-) Gastos de Ventas', 'Gastos Operativos', float(actual.get('gastosVentas', 0)), float(anterior.get('gastosVentas', 0)), ventas_act, ventas_ant),
        linea('UTILIDAD OPERATIVA (EBIT)', 'Utilidad Operativa', util_operativa_act, util_operativa_ant, ventas_act, ventas_ant, True),
        linea('(-) Gastos Financieros', 'Financiero', gastos_fin_act, gastos_fin_ant, ventas_act, ventas_ant),
        linea('UTILIDAD ANTES DE IR', 'Antes de Impuestos', util_antes_ir_act, util_antes_ir_ant, ventas_act, ventas_ant, True),
        linea('(-) Impuesto sobre la Renta (IR)', 'Impuestos', ir_gasto_act, ir_gasto_ant, ventas_act, ventas_ant),
        linea('UTILIDAD NETA DEL EJERCICIO', 'Resultado Neto', util_neta_act, util_neta_ant, ventas_act, ventas_ant, True),
    ]

    inv_act = float(actual.get('inventarios', 0))
    cxc_act = float(actual.get('cuentasPorCobrar', 0))
    cxp_act = float(actual.get('cuentasPorPagar', 0))

    razones = {
        'liquidez': [
            {'nombre': 'Razón Circulante (Liquidez Corriente)', 'formula': 'Activo Corriente / Pasivo Corriente', 'valor': _ratio(act_corr_act, pas_corr_act), 'unidad': 'veces', 'referencia': '1.50 - 2.00 veces'},
            {'nombre': 'Prueba Ácida', 'formula': '(Activo Corriente - Inventarios) / Pasivo Corriente', 'valor': _ratio(act_corr_act - inv_act, pas_corr_act), 'unidad': 'veces', 'referencia': '>= 1.00 vez'},
            {'nombre': 'Capital de Trabajo Neto', 'formula': 'Activo Corriente - Pasivo Corriente', 'valor': round(act_corr_act - pas_corr_act, 2), 'unidad': 'C$', 'referencia': '> 0'},
        ],
        'actividad': [
            {'nombre': 'Rotación de Inventarios', 'formula': 'Costo de Ventas / Inventarios', 'valor': _ratio(costo_ventas_act, inv_act), 'unidad': 'veces', 'referencia': 'Mayor = mayor rotación'},
            {'nombre': 'Días de Inventario', 'formula': '(Inventarios / Costo de Ventas) * 360', 'valor': _ratio(360.0 * inv_act, costo_ventas_act, 1), 'unidad': 'días', 'referencia': 'Menor = mejor conversión'},
            {'nombre': 'Rotación de Cuentas por Cobrar', 'formula': 'Ventas Netas / Cuentas por Cobrar', 'valor': _ratio(ventas_act, cxc_act), 'unidad': 'veces', 'referencia': 'Según política crédito'},
            {'nombre': 'Período Medio de Cobro', 'formula': '(Cuentas por Cobrar / Ventas Netas) * 360', 'valor': _ratio(cxc_act * 360.0, ventas_act, 1), 'unidad': 'días', 'referencia': '30 - 45 días'},
            {'nombre': 'Período Medio de Pago', 'formula': '(Cuentas por Pagar / Costo de Ventas) * 360', 'valor': _ratio(cxp_act * 360.0, costo_ventas_act, 1), 'unidad': 'días', 'referencia': 'Equilibrio vs. cobro'},
        ],
        'endeudamiento': [
            {'nombre': 'Endeudamiento Total', 'formula': 'Total Pasivos / Total Activos', 'valor': _pct(total_pasivos_act, total_activos_act), 'unidad': '%', 'referencia': '<= 50% - 60%'},
            {'nombre': 'Apalancamiento (Deuda / Patrimonio)', 'formula': 'Total Pasivos / Total Patrimonio', 'valor': _ratio(total_pasivos_act, patrimonio_act), 'unidad': 'veces', 'referencia': '<= 1.50 veces'},
            {'nombre': 'Cobertura de Intereses', 'formula': 'Utilidad Operativa / Gastos Financieros', 'valor': _ratio(util_operativa_act, gastos_fin_act), 'unidad': 'veces', 'referencia': '>= 2.50 veces'},
        ],
        'rentabilidad': [
            {'nombre': 'Margen Bruto', 'formula': '(Utilidad Bruta / Ventas Netas) * 100', 'valor': _pct(util_bruta_act, ventas_act), 'unidad': '%', 'referencia': 'Según sector'},
            {'nombre': 'Margen Operativo', 'formula': '(Utilidad Operativa / Ventas Netas) * 100', 'valor': _pct(util_operativa_act, ventas_act), 'unidad': '%', 'referencia': 'Eficiencia operativa'},
            {'nombre': 'Margen Neto', 'formula': '(Utilidad Neta / Ventas Netas) * 100', 'valor': _pct(util_neta_act, ventas_act), 'unidad': '%', 'referencia': 'Rentabilidad neta'},
            {'nombre': 'ROA (Rentabilidad sobre Activos)', 'formula': '(Utilidad Neta / Total Activos) * 100', 'valor': _pct(util_neta_act, total_activos_act), 'unidad': '%', 'referencia': 'Rendimiento activos'},
            {'nombre': 'ROE (Rentabilidad sobre Patrimonio)', 'formula': '(Utilidad Neta / Total Patrimonio) * 100', 'valor': _pct(util_neta_act, patrimonio_act), 'unidad': '%', 'referencia': 'Rendimiento capital'},
        ],
    }

    return {
        'balanceGeneralVertical': balance_vertical,
        'estadoResultadosVertical': resultados_vertical,
        'razonesFinancieras': razones,
        'cuadreBalanceActual': round(total_activos_act - (total_pasivos_act + patrimonio_act), 2),
    }


@app.get('/')
def index():
    return send_file(BASE_DIR / 'ContabERP.html')


@app.get('/api/health')
def health():
    try:
        with db_connect() as conn:
            conn.execute('SELECT 1')
        return jsonify(ok=True, database=True, authenticated=bool(session.get('contaberp_user')), user=session.get('contaberp_user'))
    except Exception as exc:
        app.logger.exception('Database health check failed')
        return jsonify(ok=False, database=False, error=str(exc)), 503


@app.post('/api/login')
def login():
    body = request.get_json(silent=True) or {}
    if not ADMIN_PASSWORD:
        return jsonify(ok=False, error='El administrador debe configurar ADMIN_PASSWORD en el servidor.'), 503
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')
    if username != ADMIN_USER or password != ADMIN_PASSWORD:
        return jsonify(ok=False, error='Usuario o contraseña incorrectos.'), 401
    session.clear()
    session['contaberp_user'] = username
    return jsonify(ok=True, user=username)


@app.post('/api/logout')
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get('/api/state')
@login_required
def get_state():
    try:
        with db_connect() as conn:
            row = conn.execute('SELECT state, revision FROM contaberp_state WHERE id=1').fetchone()
        return jsonify(ok=True, state=row[0] if row else None, revision=int(row[1]) if row else 0)
    except Exception as exc:
        app.logger.exception('Could not load ERP state')
        return jsonify(ok=False, error=f'No se pudo leer PostgreSQL: {exc}'), 503


@app.post('/api/state')
@login_required
def save_state():
    body = request.get_json(silent=True) or {}
    state = body.get('state')
    if not isinstance(state, dict):
        return jsonify(ok=False, error='El estado enviado no tiene un formato válido.'), 400
    state.pop('loggedInUser', None)
    try:
        expected = int(body.get('expectedRevision') or 0)
        with db_connect() as conn:
            row = conn.execute('''
                INSERT INTO contaberp_state (id, state, revision, updated_at)
                VALUES (1, %s, 1, NOW())
                ON CONFLICT (id) DO UPDATE
                  SET state=EXCLUDED.state, revision=contaberp_state.revision + 1, updated_at=NOW()
                  WHERE contaberp_state.revision = %s
                RETURNING revision
            ''', (Jsonb(state), expected)).fetchone()
            if not row:
                current = conn.execute('SELECT revision FROM contaberp_state WHERE id=1').fetchone()
                return jsonify(ok=False, error='Otro usuario guardó cambios primero. La pantalla se actualizará con la información central; revise su último cambio antes de volver a guardarlo.', revision=int(current[0]) if current else 0), 409
        return jsonify(ok=True, saved=True, revision=int(row[0]))
    except Exception as exc:
        app.logger.exception('Could not save ERP state')
        return jsonify(ok=False, error=f'No se pudo guardar en PostgreSQL: {exc}'), 503


@app.post('/api/planilla/calcular')
@login_required
def api_calcular_planilla():
    body = request.get_json(silent=True) or {}
    workers = body.get('workers') or []
    novedades = body.get('novedades') or []
    inss_lab = float(body.get('inssLaboralPct') or 7.0)
    inss_pat = float(body.get('inssPatronalPct') or 21.5)

    nov_by_worker = {}
    for n in novedades:
        wid = str(n.get('workerId') or '')
        if wid:
            nov_by_worker[wid] = n

    lineas = [calcular_linea_planilla(w, nov_by_worker.get(str(w.get('id') or '')), inss_lab, inss_pat) for w in workers]

    contabilizacion = {}
    for l in lineas:
        clave = f"{l['area']} | {l['tipoCargo']} | {l['cargo']}"
        if clave not in contabilizacion:
            contabilizacion[clave] = {
                'area': l['area'],
                'tipoCargo': l['tipoCargo'],
                'cargo': l['cargo'],
                'cuentaGastoSalario': l['cuentaGastoSalario'],
                'cuentaGastoInss': l['cuentaGastoInss'],
                'salarioDevengado': 0.0,
                'inssPatronal': 0.0,
                'inssLaboral': 0.0,
                'irMensual': 0.0,
                'netoPagar': 0.0,
            }
        grp = contabilizacion[clave]
        for campo in ('salarioDevengado', 'inssPatronal', 'inssLaboral', 'irMensual', 'netoPagar'):
            grp[campo] = round(grp[campo] + l[campo], 2)

    return jsonify(ok=True, lineas=lineas, contabilizacionPorCargoArea=list(contabilizacion.values()))


@app.post('/api/inss/novedades.csv')
@login_required
def export_novedades_csv():
    body = request.get_json(silent=True) or {}
    filas = body.get('filas') or []
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['N_INSS', 'CEDULA', 'NOMBRE_TRABAJADOR', 'TIPO_CARGO', 'CARGO', 'AREA', 'CODIGO_NOVEDAD', 'DESCRIPCION_NOVEDAD', 'DIAS', 'SALARIO_BASE', 'NUEVO_SALARIO', 'OBSERVACION'])
    for r in filas:
        writer.writerow([
            r.get('inssNumero', ''),
            r.get('cedula', ''),
            r.get('nombre', ''),
            r.get('tipoCargo', ''),
            r.get('cargo', ''),
            r.get('area', ''),
            r.get('codigoNovedad', ''),
            INSS_NOVEDAD_CODES.get(str(r.get('codigoNovedad') or ''), ''),
            r.get('dias', ''),
            r.get('salarioBase', ''),
            r.get('nuevoSalario', ''),
            r.get('observacion', ''),
        ])
    return Response(
        output.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="novedades_inss.csv"'},
    )


@app.post('/api/estados-financieros/analisis')
@login_required
def api_analisis_financiero():
    body = request.get_json(silent=True) or {}
    actual = body.get('periodoActual') or {}
    anterior = body.get('periodoAnterior') or {}
    return jsonify(ok=True, **calcular_analisis_financiero(actual, anterior))


with app.app_context():
    try:
        init_db()
        app.logger.info('PostgreSQL listo.')
    except Exception:
        app.logger.exception('PostgreSQL todavía no está disponible; se reintentará al recibir solicitudes.')
