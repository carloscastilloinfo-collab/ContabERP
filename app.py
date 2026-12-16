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
ADMIN_USER = os.environ.get('ADMIN_USER', 'contador@pacifico.ni')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '123456')
_DB_INITIALIZED = False

INSS_NOVEDAD_CODES = {
    '0': 'Ordinario / Sin novedad',
    '1': 'Ingreso / Normal',
    '2': 'Baja',
    '3': 'Cambio de salario',
    '4': 'Incompleto',
    '9': 'Subsidio',
}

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
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contaberp_state (
                    id SMALLINT PRIMARY KEY CHECK (id = 1),
                    state JSONB NOT NULL,
                    revision BIGINT NOT NULL DEFAULT 1,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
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


def calcular_ir_anual_ley_822(renta_neta_anual: float) -> float:
    if renta_neta_anual <= 100000.00:
        return 0.0
    for min_r, max_r, base, tasa, exceso_sobre in TABLA_IR_LEY_822:
        if min_r <= renta_neta_anual <= max_r:
            return round(base + max(0.0, renta_neta_anual - exceso_sobre) * tasa, 2)
    return 0.0


def calcular_linea_planilla(worker: dict, nov: dict | None = None, inss_laboral_pct: float = 7.0, inss_patronal_pct: float = 22.5) -> dict:
    nov = nov or {}
    codigo = str(nov.get('codigo') or worker.get('noveltyCode') or worker.get('codigoNovedad') or '0').strip()
    salario_base = float(nov.get('nuevoSalario') if codigo == '3' and nov.get('nuevoSalario') is not None else worker.get('baseSalary') or worker.get('salarioMensual') or 0)
    dias_trabajados = float(nov.get('dias') if nov.get('dias') is not None else worker.get('daysWorked') or 30)
    dias_trabajados = max(0.0, min(30.0, dias_trabajados))

    if codigo == '2':
        salario_devengado = 0.0
        monto_subsidio_ref = 0.0
    elif codigo == '9':
        dias_subsidio = max(0.0, min(30.0, float(nov.get('diasSubsidio') or (30.0 - dias_trabajados))))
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
        'inssNumero': worker.get('inssNo') or worker.get('inssNumero', ''),
        'nombre': worker.get('name') or worker.get('nombre', ''),
        'cargo': worker.get('position') or worker.get('cargo', 'General'),
        'area': worker.get('department') or worker.get('area', 'Administración'),
        'codigoNovedad': codigo,
        'descripcionNovedad': INSS_NOVEDAD_CODES.get(codigo, 'Otro'),
        'dias': dias_trabajados,
        'salarioBase': round(salario_base, 2),
        'salarioDevengado': salario_devengado,
        'inssLaboral': inss_laboral,
        'inssPatronal': inss_patronal,
        'irMensual': ir_mensual,
        'netoPagar': neto_pagar,
    }


@app.get('/')
def index():
    html_file = BASE_DIR / 'ContabERP.html'
    if not html_file.exists():
        html_file = BASE_DIR / 'ContabERP (1).html'
    return send_file(html_file)


@app.get('/api/health')
def health():
    if not DATABASE_URL:
        return jsonify(ok=True, database=False, mode='local-fallback', authenticated=bool(session.get('contaberp_user')), user=session.get('contaberp_user'))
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
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')

    if ADMIN_PASSWORD and username == ADMIN_USER and password == ADMIN_PASSWORD:
        session.clear()
        session['contaberp_user'] = username
        session['contaberp_role'] = 'admin'
        return jsonify(ok=True, user=username, role='admin')

    if DATABASE_URL:
        try:
            with db_connect() as conn:
                row = conn.execute('SELECT state FROM contaberp_state WHERE id=1').fetchone()
            st = row[0] if row and isinstance(row[0], dict) else {}
            for u in st.get('users', []):
                if u.get('active', True) and str(u.get('username') or '').strip() == username and str(u.get('password') or '') == password:
                    session.clear()
                    session['contaberp_user'] = username
                    session['contaberp_role'] = u.get('role', 'contador')
                    return jsonify(ok=True, user=username, role=u.get('role', 'contador'))
        except Exception:
            app.logger.exception('Error verificando usuarios en base de datos')

    return jsonify(ok=False, error='Usuario o contraseña incorrectos.'), 401


@app.post('/api/logout')
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get('/api/state')
@login_required
def get_state():
    if not DATABASE_URL:
        return jsonify(ok=True, state=None, revision=0, currentUser=session.get('contaberp_user'), currentRole=session.get('contaberp_role', 'admin'))
    try:
        with db_connect() as conn:
            row = conn.execute('SELECT state, revision FROM contaberp_state WHERE id=1').fetchone()
        return jsonify(
            ok=True,
            state=row[0] if row else None,
            revision=int(row[1]) if row else 0,
            currentUser=session.get('contaberp_user'),
            currentRole=session.get('contaberp_role', 'admin'),
        )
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
    state.pop('authenticated', None)
    if not DATABASE_URL:
        return jsonify(ok=True, saved=True, revision=0)
    try:
        expected = int(body.get('expectedRevision') or 0)
        with db_connect() as conn:
            row = conn.execute("""
                INSERT INTO contaberp_state (id, state, revision, updated_at)
                VALUES (1, %s, 1, NOW())
                ON CONFLICT (id) DO UPDATE
                  SET state=EXCLUDED.state, revision=contaberp_state.revision + 1, updated_at=NOW()
                  WHERE contaberp_state.revision = %s
                RETURNING revision
            """, (Jsonb(state), expected)).fetchone()
            if not row:
                current = conn.execute('SELECT revision FROM contaberp_state WHERE id=1').fetchone()
                return jsonify(
                    ok=False,
                    error='Otro usuario guardó cambios primero. Se actualizará la información.',
                    revision=int(current[0]) if current else 0
                ), 409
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
    inss_pat = float(body.get('inssPatronalPct') or 22.5)
    nov_by_worker = {str(n.get('workerId')): n for n in novedades if n.get('workerId')}
    lineas = [calcular_linea_planilla(w, nov_by_worker.get(str(w.get('id'))), inss_lab, inss_pat) for w in workers]
    return jsonify(ok=True, lineas=lineas)


@app.post('/api/inss/novedades.csv')
@login_required
def export_novedades_csv():
    body = request.get_json(silent=True) or {}
    filas = body.get('filas') or []
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['N_INSS', 'NOMBRE_TRABAJADOR', 'CARGO', 'AREA', 'CODIGO_NOVEDAD', 'DESCRIPCION_NOVEDAD', 'DIAS', 'SALARIO_BASE', 'OBSERVACION'])
    for r in filas:
        writer.writerow([
            r.get('inssNo', ''),
            r.get('name', ''),
            r.get('position', ''),
            r.get('department', ''),
            r.get('noveltyCode', ''),
            INSS_NOVEDAD_CODES.get(str(r.get('noveltyCode') or ''), ''),
            r.get('daysWorked', ''),
            r.get('baseSalary', ''),
            r.get('noveltyNote', ''),
        ])
    return Response(
        output.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="novedades_inss.csv"'},
    )


if DATABASE_URL:
    with app.app_context():
        try:
            init_db()
            app.logger.info('PostgreSQL listo.')
        except Exception:
            app.logger.exception('PostgreSQL todavía no está disponible; se reintentará al recibir solicitudes.')

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=True)
