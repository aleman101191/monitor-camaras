#!/usr/bin/env python3
"""
Reporte de cada prueba (propuesta A). Solo lee el historial que ya guarda el monitor.

Para una prueba, o para un rango de horas, arma tres archivos en datos/<EQPT>/reportes/:
  .html  resumen, gráficas, pasos, desviaciones, alarmas, pausas, huecos y eventos
  .pdf   lo mismo en PDF (hecho aquí mismo, sin instalar nada)
  .csv   los renglones de la prueba, para abrirlos en Excel
Cada reporte dice de dónde salen los datos. Es un resumen de apoyo: si el procedimiento de la
prueba pide el registro del controlador, ese sigue siendo el que vale.
"""
import csv
import datetime
import html
import json
import math
import os
import re
import time

import desviacion as DV
import uso as U

EN_PERFIL = ('corriendo', 'pausa')
EN_CONDICION = ('corriendo', 'pausa', 'manual')
CAMPOS_CSV = ['fecha_hora', 'conexion', 'estado', 'temp_c', 'temp_sp_c', 'hum_pct', 'hum_sp_pct', 'perfil',
              'paso', 'transcurrido_paso', 'restante_paso', 'alarma', 'alarmas', 'error', 'estado_codigo']
ARCHIVO = re.compile(r'^[A-Za-z0-9_-]{1,40}_\d{4}-\d{2}-\d{2}_\d{4}(_[A-Za-z0-9-]{1,30})?(_\d{1,3})?\.(html|pdf|csv)$')
MAX_DIAS = 31
VERSION = '2.1'


class ErrorReporte(Exception):
    """No se pudo hacer el reporte, con un mensaje entendible."""


# ------------------------------------------------------------------ utilidades

def _num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _epoch(texto):
    try:
        return time.mktime(datetime.datetime.strptime(texto.strip(), '%Y-%m-%d %H:%M:%S').timetuple())
    except (AttributeError, ValueError):
        return None


def fecha_hora(t):
    return time.strftime('%b %d, %Y %H:%M', time.localtime(t))


def hora_corta(t, con_dia=False):
    return time.strftime('%b %d %H:%M' if con_dia else '%H:%M', time.localtime(t))


def duracion(seg):
    seg = int(max(0, round(seg)))
    d, h, m = seg // 86400, seg % 86400 // 3600, seg % 3600 // 60
    if d:
        return '%d d %d h %02d min' % (d, h, m)
    if h:
        return '%d h %02d min' % (h, m)
    return '%d min' % m


def _f(v, unidad='', dec=1):
    return '—' if v is None else ('%.*f %s' % (dec, v, unidad)).strip()


def _cerca(a, b, tol=0.05):
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(a - b) <= tol


# ------------------------------------------------------------------ leer el historial

def leer_filas(carpeta, desde, hasta):
    filas = []
    dia = datetime.date.fromtimestamp(desde)
    ultimo = datetime.date.fromtimestamp(hasta)
    while dia <= ultimo:
        ruta = os.path.join(carpeta, dia.strftime('%Y-%m-%d') + '.csv')
        if os.path.exists(ruta):
            try:
                with open(ruta, newline='', encoding='utf-8-sig') as f:
                    for crudo in csv.DictReader(f):
                        t = _epoch(crudo.get('fecha_hora'))
                        if t is not None and desde <= t <= hasta:
                            filas.append(_normalizar(crudo, t))
            except (OSError, csv.Error, UnicodeDecodeError):
                pass
        dia += datetime.timedelta(days=1)
    filas.sort(key=lambda f: f['t'])
    return filas


def _normalizar(c, t):
    ok = (c.get('conexion') or 'ok').strip() == 'ok'
    return {
        't': t, 'crudo': c,
        'estado': U.categoria(c.get('estado_codigo'), c.get('estado'), 'ok' if ok else 'no'),
        'estado_texto': c.get('estado') or '',
        'conexion': 'ok' if ok else 'sin_conexion',
        'temp': _num(c.get('temp_c')), 'temp_sp': _num(c.get('temp_sp_c')),
        'hum': _num(c.get('hum_pct')), 'hum_sp': _num(c.get('hum_sp_pct')),
        'perfil': (c.get('perfil') or '').strip(), 'paso': (c.get('paso') or '').strip(),
        'alarma': (c.get('alarma') or '').strip().lower() in ('sí', 'si'),
        'alarmas': (c.get('alarmas') or '').strip(),
    }


def leer_eventos(carpeta, desde, hasta):
    salida = []
    ruta = os.path.join(carpeta, 'eventos.csv')
    try:
        with open(ruta, newline='', encoding='utf-8-sig') as f:
            for fila in csv.DictReader(f):
                t = _epoch(fila.get('fecha_hora'))
                if t is not None and desde - 1 <= t <= hasta + 1:
                    salida.append((t, fila.get('evento') or ''))
    except (OSError, csv.Error, UnicodeDecodeError):
        pass
    return salida


def ventana_ultima_prueba(carpeta, hasta=None, dias=14):
    """Busca la última prueba en el historial: el último tramo seguido corriendo o en pausa, con el mismo perfil."""
    hasta = hasta or time.time()
    filas = leer_filas(carpeta, hasta - dias * 86400, hasta)
    ultima = next((i for i in range(len(filas) - 1, -1, -1) if filas[i]['estado'] in EN_PERFIL), None)
    if ultima is None:
        return None
    perfil = filas[ultima]['perfil']

    def mismo(f):
        return f['estado'] in EN_PERFIL and (not perfil or not f['perfil'] or f['perfil'] == perfil)

    j = ultima
    while j > 0:
        if mismo(filas[j - 1]):
            j -= 1
            continue
        if filas[j - 1]['estado'] == 'sin_conexion':     # se brinca los huecos sin conexión
            k = j - 1
            while k >= 0 and filas[k]['estado'] == 'sin_conexion':
                k -= 1
            if k >= 0 and mismo(filas[k]):
                j = k
                continue
        break
    en_curso = ultima == len(filas) - 1
    # Si antes del primer renglón de la prueba hay un hueco largo, el monitor estaba apagado: no se sabe cuándo empezó
    empezo_antes = j == 0 or filas[j]['t'] - filas[j - 1]['t'] > 900
    return {'inicio': filas[j]['t'], 'fin': filas[ultima]['t'] if en_curso else filas[ultima + 1]['t'],
            'perfil': perfil, 'en_curso': en_curso, 'empezo_antes': empezo_antes}


# ------------------------------------------------------------------ análisis

def _intervalos(filas, condicion, segundos, fin, etiqueta=None):
    salida, actual = [], None
    for f in filas:
        if condicion(f):
            texto = etiqueta(f) if etiqueta else ''
            if actual is None:
                actual = [f['t'], None, texto]
            elif texto and texto not in actual[2]:
                actual[2] = (actual[2] + '; ' + texto) if actual[2] else texto
            actual[1] = min(f['t'] + segundos, fin)
        elif actual is not None:
            actual[1] = f['t']
            salida.append(tuple(actual))
            actual = None
    if actual is not None:
        salida.append(tuple(actual))
    return salida


def _huecos(filas, inicio, fin, segundos):
    limite = 2.5 * segundos
    huecos, anterior = [], inicio
    for f in filas:
        if f['t'] - anterior > limite:
            huecos.append((anterior, f['t'], 'No saved rows (the monitor was off or without power)'))
        anterior = f['t']
    if fin - anterior > limite:
        huecos.append((anterior, fin, 'No saved rows'))
    huecos += [(a, b, 'No connection to the chamber') for a, b, _ in
               _intervalos(filas, lambda f: f['conexion'] != 'ok', segundos, fin)]
    return sorted(huecos)


def _pasos(filas):
    validas = [f for f in filas if f['conexion'] == 'ok' and f['estado'] in EN_CONDICION and f['temp_sp'] is not None]
    segs, anterior = [], None
    for f in validas:
        nuevo = {'tipo': 'mantener', 'desde': f['t'], 'hasta': f['t'], 'sp_t': f['temp_sp'], 'sp_h': f['hum_sp'],
                 'sp_t_fin': f['temp_sp'], 'sp_h_fin': f['hum_sp'], 'paso': f['paso']}
        if anterior is None or f['t'] - anterior['t'] > 3600:
            segs.append(nuevo)
        elif _cerca(f['temp_sp'], anterior['temp_sp']) and _cerca(f['hum_sp'], anterior['hum_sp']):
            if segs[-1]['tipo'] == 'mantener':
                segs[-1]['hasta'] = f['t']
            else:
                segs.append(nuevo)
        elif segs[-1]['tipo'] == 'rampa':
            segs[-1].update(hasta=f['t'], sp_t_fin=f['temp_sp'], sp_h_fin=f['hum_sp'])
        else:
            segs.append({'tipo': 'rampa', 'desde': anterior['t'], 'hasta': f['t'], 'sp_t': anterior['temp_sp'],
                         'sp_h': anterior['hum_sp'], 'sp_t_fin': f['temp_sp'], 'sp_h_fin': f['hum_sp'], 'paso': f['paso']})
        anterior = f
    if len(segs) > 1:
        segs = [s for s in segs if not (s['tipo'] == 'mantener' and s['hasta'] - s['desde'] < 1)]
    for s in segs:
        if s['tipo'] == 'rampa' and s['hasta'] - s['desde'] <= 70:
            s['tipo'] = 'cambio'
    return segs


def _estadistica(valores):
    valores = [v for v in valores if v is not None]
    if not valores:
        return None
    return {'min': min(valores), 'max': max(valores), 'prom': sum(valores) / len(valores)}


def analizar(filas, inicio, fin, tol, segundos, eventos):
    en_perfil = [f for f in filas if f['conexion'] == 'ok' and f['estado'] in EN_PERFIL]
    base = en_perfil or [f for f in filas if f['conexion'] == 'ok']
    dv = DV.analizar(filas, tol, segundos)
    alarmas = _intervalos(filas, lambda f: f['alarma'], segundos, fin, lambda f: f['alarmas'])
    pausas = _intervalos(filas, lambda f: f['estado'] == 'pausa', segundos, fin)
    huecos = _huecos(filas, inicio, fin, segundos)
    con_datos = sum(1 for f in filas if f['conexion'] == 'ok') * segundos
    hay_hum = any(f['hum'] is not None for f in filas)
    return {
        'renglones': len(filas),
        'temp': _estadistica(f['temp'] for f in base),
        'hum': _estadistica(f['hum'] for f in base) if hay_hum else None,
        'hay_hum': hay_hum,
        'pasos': _pasos(filas),
        'minutos_fuera': dv['minutos_fuera'],
        'desviaciones': dv['desviaciones'],
        'alarmas': alarmas,
        'pausas': pausas,
        'huecos': huecos,
        'minutos_hueco': round(sum(b - a for a, b, _ in huecos) / 60, 1),
        'cobertura': min(100, round(100 * con_datos / max(fin - inicio, 1))) if filas else 0,
        'eventos': eventos,
        'perfiles': sorted({f['perfil'] for f in filas if f['perfil']}),
    }


def resumen_corto(a):
    """Lo más importante, para la tarjeta de Teams y la lista de la página."""
    r = {'temp_min': a['temp']['min'] if a['temp'] else None, 'temp_max': a['temp']['max'] if a['temp'] else None,
         'hum_min': a['hum']['min'] if a['hum'] else None, 'hum_max': a['hum']['max'] if a['hum'] else None,
         'minutos_fuera_temp': a['minutos_fuera']['temp'], 'minutos_fuera_hum': a['minutos_fuera']['hum'],
         'desviaciones': len(a['desviaciones']), 'alarmas': len(a['alarmas']), 'pausas': len(a['pausas']),
         'minutos_hueco': a['minutos_hueco'], 'cobertura': a['cobertura']}
    return r


# ------------------------------------------------------------------ escalas para las gráficas

def _bonito(x):
    if x <= 0:
        return 1
    e = 10 ** math.floor(math.log10(x))
    f = x / e
    return (1 if f < 1.5 else 2 if f < 3 else 5 if f < 7 else 10) * e


def escala(vmin, vmax, n=5):
    if vmax - vmin < 1e-9:
        vmin, vmax = vmin - 1, vmax + 1
    paso = _bonito((vmax - vmin) / n)
    a = math.floor(vmin / paso) * paso
    b = math.ceil(vmax / paso) * paso
    marcas = [round(a + i * paso, 6) for i in range(int(round((b - a) / paso)) + 1)]
    return a, b, marcas, paso


def marcas_tiempo(inicio, fin, n=6):
    dur = max(fin - inicio, 60)
    opciones = [300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 345600, 604800]
    paso = next((p for p in opciones if dur / p <= n), opciones[-1])
    desfase = time.localtime(inicio).tm_gmtoff
    t = math.ceil((inicio + desfase) / paso) * paso - desfase
    salida = []
    while t <= fin:
        salida.append(t)
        t += paso
    con_dia = dur > 30 * 3600 or time.localtime(inicio).tm_yday != time.localtime(fin).tm_yday
    return salida, con_dia


def tramos(filas, clave, segundos, maximo=900):
    """Serie (t, v) partida donde faltan datos, y reducida para dibujarla sin perder picos."""
    salida, actual, anterior = [], [], None
    for f in filas:
        v = f.get(clave) if f['conexion'] == 'ok' else None
        if v is None or (anterior is not None and f['t'] - anterior > 3 * segundos):
            if len(actual) > 1:
                salida.append(actual)
            actual = []
        if v is not None:
            actual.append((f['t'], v))
            anterior = f['t']
    if len(actual) > 1:
        salida.append(actual)
    total = sum(len(s) for s in salida)
    if total > maximo:
        factor = total / maximo
        salida = [_reducir(s, max(4, int(len(s) / factor))) for s in salida]
    return salida


def _reducir(puntos, maximo):
    if len(puntos) <= maximo:
        return puntos
    grupos = max(1, maximo // 2)
    tam = len(puntos) / grupos
    salida = []
    for g in range(grupos):
        trozo = puntos[int(g * tam):int((g + 1) * tam)]
        if not trozo:
            continue
        bajo = min(trozo, key=lambda p: p[1])
        alto = max(trozo, key=lambda p: p[1])
        salida.extend(sorted({bajo, alto}, key=lambda p: p[0]))
    return salida


def _datos_grafica(filas, clave, clave_sp, tol, segundos):
    pv = tramos(filas, clave, segundos)
    sp = tramos(filas, clave_sp, segundos)
    valores = [v for s in pv + sp for _, v in s]
    if not valores:
        return None
    vmin, vmax = min(valores), max(valores)
    if sp:
        vmin = min(vmin, min(v for s in sp for _, v in s) - tol)
        vmax = max(vmax, max(v for s in sp for _, v in s) + tol)
    margen = (vmax - vmin) * 0.05
    a, b, marcas, _ = escala(vmin - margen, vmax + margen)
    return {'pv': pv, 'sp': sp, 'a': a, 'b': b, 'marcas': marcas}


# ------------------------------------------------------------------ HTML

COLOR_PV = '#0d6a73'
COLOR_SP = '#55656d'
COLOR_DESV = '#c0392b'


def svg_grafica(filas, clave, clave_sp, unidad, tol, inicio, fin, segundos, desviaciones, huecos):
    datos = _datos_grafica(filas, clave, clave_sp, tol, segundos)
    if not datos:
        return ''
    W, H, ml, mr, mt, mb = 900, 260, 58, 14, 12, 28
    a, b = datos['a'], datos['b']
    span = max(fin - inicio, 1)

    def X(t):
        return ml + (min(max(t, inicio), fin) - inicio) / span * (W - ml - mr)

    def Y(v):
        return mt + (b - v) / (b - a) * (H - mt - mb)

    p = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s" xmlns="http://www.w3.org/2000/svg">' % (W, H, html.escape(unidad))]
    for x0, x1, _ in huecos:
        p.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="#9aa5ab" fill-opacity="0.18"/>' % (
            X(x0), mt, max(1, X(x1) - X(x0)), H - mt - mb))
    for d in desviaciones:
        if d['canal'] == clave and d.get('inicio') and d.get('fin'):
            p.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="%s" fill-opacity="0.12"/>' % (
                X(d['inicio']), mt, max(1, X(d['fin']) - X(d['inicio'])), H - mt - mb, COLOR_DESV))
    for m in datos['marcas']:
        y = Y(m)
        p.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="#d5dee1" stroke-width="1"/>' % (ml, W - mr, y, y))
        p.append('<text x="%d" y="%.1f" font-size="11" text-anchor="end" fill="#55656d">%g</text>' % (ml - 6, y + 4, m))
    marcas, con_dia = marcas_tiempo(inicio, fin)
    for t in marcas:
        x = X(t)
        p.append('<line x1="%.1f" x2="%.1f" y1="%d" y2="%d" stroke="#e6ecee" stroke-width="1"/>' % (x, x, mt, H - mb))
        p.append('<text x="%.1f" y="%d" font-size="11" text-anchor="middle" fill="#55656d">%s</text>' % (
            x, H - 9, hora_corta(t, con_dia)))
    for s in datos['sp']:
        arriba = ' '.join('%.1f,%.1f' % (X(t), Y(v + tol)) for t, v in s)
        abajo = ' '.join('%.1f,%.1f' % (X(t), Y(v - tol)) for t, v in reversed(s))
        p.append('<polygon points="%s %s" fill="%s" fill-opacity="0.10"/>' % (arriba, abajo, COLOR_PV))
        p.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="1.4" stroke-dasharray="5 4"/>' % (
            ' '.join('%.1f,%.1f' % (X(t), Y(v)) for t, v in s), COLOR_SP))
    for s in datos['pv']:
        p.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="1.8" stroke-linejoin="round"/>' % (
            ' '.join('%.1f,%.1f' % (X(t), Y(v)) for t, v in s), COLOR_PV))
    p.append('<rect x="%d" y="%d" width="%d" height="%d" fill="none" stroke="#c9d3d6"/>' % (ml, mt, W - ml - mr, H - mt - mb))
    p.append('<text x="12" y="%d" font-size="11" fill="#55656d" transform="rotate(-90 12 %d)" text-anchor="middle">%s</text>' % (
        (H - mb + mt) // 2, (H - mb + mt) // 2, html.escape(unidad)))
    p.append('</svg>')
    return ''.join(p)


def _tabla_html(columnas, filas, vacio):
    if not filas:
        return '<p class="vacio">%s</p>' % html.escape(vacio)
    cab = ''.join('<th>%s</th>' % html.escape(c) for c in columnas)
    cuerpo = ''.join('<tr>%s</tr>' % ''.join('<td>%s</td>' % html.escape(str(v)) for v in f) for f in filas)
    return '<div class="tabla"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (cab, cuerpo)


def _texto_sp(s, hay_hum):
    def uno(t, h):
        return _f(t, '°C') + ((' · ' + _f(h, '%RH', 0)) if hay_hum and h is not None else '')
    if s['tipo'] == 'mantener':
        return uno(s['sp_t'], s['sp_h'])
    return '%s → %s' % (uno(s['sp_t'], s['sp_h']), uno(s['sp_t_fin'], s['sp_h_fin']))


def secciones(meta, a):
    """Contenido común del HTML y del PDF: lista de (titulo, columnas, filas, texto_si_vacio)."""
    hay_hum = a['hay_hum']
    nombre_paso = {'mantener': 'Hold', 'rampa': 'Ramp', 'cambio': 'Setpoint change'}
    pasos = [(nombre_paso[s['tipo']], hora_corta(s['desde'], True), hora_corta(s['hasta'], True),
              duracion(s['hasta'] - s['desde']), _texto_sp(s, hay_hum), s.get('paso') or '') for s in a['pasos'][:60]]
    if len(a['pasos']) > 60:
        pasos.append(('…', '', '', '', 'and %d more segments (see the CSV)' % (len(a['pasos']) - 60), ''))
    canal = {'temp': 'Temperature', 'hum': 'Humidity'}
    unidad = {'temp': '°C', 'hum': '%RH'}
    desv = [(canal[d['canal']], hora_corta(d['inicio'], True), hora_corta(d['fin'], True), duracion(d['fin'] - d['inicio']),
             _f(d.get('sp'), unidad[d['canal']]), '%+.1f %s' % (d.get('max_dif') or 0, unidad[d['canal']]), d.get('motivo') or '')
            for d in a['desviaciones'] if d.get('inicio') and d.get('fin')]
    alarmas = [(hora_corta(x, True), hora_corta(y, True), duracion(y - x), t or 'Alarm') for x, y, t in a['alarmas']]
    pausas = [(hora_corta(x, True), hora_corta(y, True), duracion(y - x)) for x, y, _ in a['pausas']]
    huecos = [(hora_corta(x, True), hora_corta(y, True), duracion(y - x), t) for x, y, t in a['huecos']]
    eventos = [(hora_corta(t, True), texto) for t, texto in a['eventos'][-80:]]
    return [
        ('Profile steps from the setpoint', ['Segment', 'From', 'To', 'Duration', 'Setpoint', 'Step'], pasos,
         'There were no rows with a setpoint in this range.'),
        ('Deviations (more than %g min out of tolerance)' % meta['tolerancia']['minutos'],
         ['Channel', 'From', 'To', 'Duration', 'Setpoint', 'Max', 'How it ended'], desv, 'There were no deviations.'),
        ('Chamber alarms', ['From', 'To', 'Duration', 'Alarm'], alarmas, 'There were no alarms.'),
        ('Pauses', ['From', 'To', 'Duration'], pausas, 'There were no pauses.'),
        ('Gaps without data', ['From', 'To', 'Duration', 'What happened'], huecos, 'No data is missing.'),
        ('Logged events', ['Time', 'Event'], eventos, 'There are no events in this range.'),
    ]


def ficha(meta, a):
    tol = meta['tolerancia']
    wrs = '; '.join('%s · %s (%s)' % (w['clave'], (w.get('titulo') or '')[:60], w.get('tecnico') or w.get('contacto') or 'no technician')
                    for w in meta.get('wrs') or []) or 'No open WR linked in Jira'
    inicio = fecha_hora(meta['inicio']) + (' (it started before the monitor\'s records)' if meta.get('empezo_antes') else '')
    fin = fecha_hora(meta['fin']) + (' (still running)' if meta.get('en_curso') else '')
    origen = {'prueba': 'for this test', 'cámara': 'for the chamber', 'factory default': 'factory default'}.get(tol.get('origen'), '')
    t, h = a['temp'], a['hum']
    return [
        ('Chamber', '%s · %s%s' % (meta['eqpt'], meta.get('nombre') or '', (' · ' + meta['ubicacion']) if meta.get('ubicacion') else '')),
        ('Profile', ', '.join(a['perfiles']) or meta.get('perfil') or '—'),
        ('Start', inicio),
        ('End', fin),
        ('Duration', duracion(meta['fin'] - meta['inicio'])),
        ('WR', wrs),
        ('Tolerance', '±%g °C · ±%g %%RH · %d min in a row (%s)' % (tol['temp'], tol['hum'], tol['minutos'], origen)),
        ('Temperature', '%s min · %s avg · %s max' % (_f(t['min'], '°C'), _f(t['prom'], '°C'), _f(t['max'], '°C')) if t else '—'),
        ('Humidity', ('%s min · %s avg · %s max' % (_f(h['min'], '%RH'), _f(h['prom'], '%RH'), _f(h['max'], '%RH'))) if h else 'No humidity'),
        ('Out of tolerance', '%g min of temperature%s' % (a['minutos_fuera']['temp'],
                                                              (' · %g min of humidity' % a['minutos_fuera']['hum']) if h else '')),
        ('Deviations', str(len(a['desviaciones']))),
        ('Alarms', str(len(a['alarmas']))),
        ('Pauses', str(len(a['pausas']))),
        ('Data', '%d %% of the time with readings · %s without data' % (a['cobertura'], duracion(a['minutos_hueco'] * 60))),
        ('Made', '%s · %s' % (fecha_hora(meta['creado']), meta.get('motivo') or '')),
    ]


def escribir_html(ruta, meta, a, filas):
    tol = meta['tolerancia']
    g_t = svg_grafica(filas, 'temp', 'temp_sp', '°C', tol['temp'], meta['inicio'], meta['fin'], meta['segundos'],
                      a['desviaciones'], a['huecos'])
    g_h = svg_grafica(filas, 'hum', 'hum_sp', '%RH', tol['hum'], meta['inicio'], meta['fin'], meta['segundos'],
                      a['desviaciones'], a['huecos']) if a['hay_hum'] else ''
    filas_ficha = ''.join('<div><dt>%s</dt><dd>%s</dd></div>' % (html.escape(k), html.escape(v)) for k, v in ficha(meta, a))
    partes = []
    for titulo, columnas, filas_t, vacio in secciones(meta, a):
        partes.append('<section><h2>%s</h2>%s</section>' % (html.escape(titulo), _tabla_html(columnas, filas_t, vacio)))
    leyenda = meta['leyenda']
    titulo = '%s · %s' % (meta['eqpt'], ', '.join(a['perfiles']) or meta.get('perfil') or 'prueba')
    doc = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Report %(titulo)s</title>
<style>
:root { --tinta:#17242a; --tenue:#55656d; --linea:#d5dee1; --acento:#0d6a73; --suave:#dfeff0; --fondo:#f3f6f6; --hoja:#ffffff; }
* { box-sizing: border-box; }
body { margin:0; background:var(--fondo); color:var(--tinta); font-family:"IBM Plex Sans","Segoe UI",Roboto,Arial,sans-serif; font-size:14px; line-height:1.5; }
.hoja { max-width:980px; margin:0 auto; padding:28px 20px 48px; display:grid; gap:22px; background:var(--hoja); }
.ceja { font-family:ui-monospace,Consolas,monospace; font-size:12px; letter-spacing:.08em; text-transform:uppercase; color:var(--acento); }
h1 { font-size:26px; margin:2px 0 0; line-height:1.2; }
h2 { font-size:16px; margin:0 0 8px; }
.sub { color:var(--tenue); margin:0; }
dl.ficha { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:1px; background:var(--linea); border:1px solid var(--linea); border-radius:8px; overflow:hidden; margin:0; }
dl.ficha div { background:var(--hoja); padding:8px 12px; }
dl.ficha dt { font-family:ui-monospace,Consolas,monospace; font-size:11px; letter-spacing:.06em; text-transform:uppercase; color:var(--tenue); }
dl.ficha dd { margin:2px 0 0; }
figure { margin:0; display:grid; gap:6px; }
figure svg { width:100%%; height:auto; display:block; }
figcaption { color:var(--tenue); font-size:12px; }
.clave { display:flex; flex-wrap:wrap; gap:6px 16px; font-size:12px; color:var(--tenue); }
.clave span::before { content:""; display:inline-block; width:18px; height:0; vertical-align:middle; margin-right:6px; border-top:2px solid var(--acento); }
.clave .sp::before { border-top:2px dashed #55656d; }
.clave .banda::before { height:8px; border:0; background:rgba(13,106,115,.15); }
.clave .desv::before { height:8px; border:0; background:rgba(192,57,43,.2); }
.clave .hueco::before { height:8px; border:0; background:rgba(154,165,171,.3); }
.tabla { overflow-x:auto; border:1px solid var(--linea); border-radius:8px; }
table { border-collapse:collapse; width:100%%; font-size:13px; }
th, td { text-align:left; padding:6px 10px; border-bottom:1px solid var(--linea); vertical-align:top; }
th { font-family:ui-monospace,Consolas,monospace; font-size:11px; letter-spacing:.05em; text-transform:uppercase; color:var(--tenue); font-weight:500; }
tr:last-child td { border-bottom:0; }
.vacio { color:var(--tenue); margin:0; }
.leyenda { font-size:12px; color:var(--tenue); border-top:1px solid var(--linea); padding-top:12px; margin:0; }
@media print { body { background:#fff; } .hoja { padding:0; max-width:none; } section, figure { break-inside:avoid; } }
</style></head>
<body><main class="hoja">
<header><div class="ceja">Test report · chamber monitor</div><h1>%(titulo_h)s</h1>
<p class="sub">%(rango)s · %(dur)s</p></header>
<dl class="ficha">%(ficha)s</dl>
<figure><h2>Temperature</h2>%(g_t)s
<div class="clave"><span>Reading</span><span class="sp">Setpoint</span><span class="banda">Tolerance</span><span class="desv">Deviation</span><span class="hueco">No data</span></div></figure>
%(g_h)s
%(secciones)s
<p class="leyenda">%(leyenda)s</p>
</main></body></html>'''
    figura_h = ('<figure><h2>Humidity</h2>%s</figure>' % g_h) if g_h else ''
    contenido = doc % {
        'titulo': html.escape(titulo), 'titulo_h': html.escape(titulo),
        'rango': html.escape('%s → %s' % (fecha_hora(meta['inicio']), fecha_hora(meta['fin']))),
        'dur': html.escape(duracion(meta['fin'] - meta['inicio'])), 'ficha': filas_ficha,
        'g_t': g_t or '<p class="vacio">There are no temperature readings in this range.</p>',
        'g_h': figura_h, 'secciones': ''.join(partes), 'leyenda': html.escape(leyenda),
    }
    with open(ruta + '.tmp', 'w', encoding='utf-8') as f:
        f.write(contenido)
    os.replace(ruta + '.tmp', ruta)


def escribir_csv(ruta, filas):
    with open(ruta + '.tmp', 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_CSV, extrasaction='ignore', restval='')
        w.writeheader()
        for fila in filas:
            w.writerow(fila['crudo'])
    os.replace(ruta + '.tmp', ruta)


# ------------------------------------------------------------------ PDF hecho a mano (sin librerías)

ANCHOS = {' ': 278, '!': 278, '"': 355, '#': 556, '$': 556, '%': 889, '&': 667, "'": 191, '(': 333, ')': 333,
          '*': 389, '+': 584, ',': 278, '-': 333, '.': 278, '/': 278, ':': 278, ';': 278, '<': 584, '=': 584,
          '>': 584, '?': 556, '@': 1015, 'A': 667, 'B': 667, 'C': 722, 'D': 722, 'E': 667, 'F': 611, 'G': 778,
          'H': 722, 'I': 278, 'J': 500, 'K': 667, 'L': 556, 'M': 833, 'N': 722, 'O': 778, 'P': 667, 'Q': 778,
          'R': 722, 'S': 667, 'T': 611, 'U': 722, 'V': 667, 'W': 944, 'X': 667, 'Y': 667, 'Z': 611, '[': 278,
          '\\': 278, ']': 278, '^': 469, '_': 556, '`': 333, 'a': 556, 'b': 556, 'c': 500, 'd': 556, 'e': 556,
          'f': 278, 'g': 556, 'h': 556, 'i': 222, 'j': 222, 'k': 500, 'l': 222, 'm': 833, 'n': 556, 'o': 556,
          'p': 556, 'q': 556, 'r': 333, 's': 500, 't': 278, 'u': 556, 'v': 500, 'w': 722, 'x': 500, 'y': 500,
          'z': 500, '{': 334, '|': 260, '}': 334, '~': 584, '°': 400, '±': 584, '·': 278, '–': 556, '—': 1000,
          '…': 1000, 'í': 278, 'Í': 278, 'ì': 278}
REEMPLAZOS_PDF = {'−': '-', '→': '->', '≈': '~', '≤': '<=', '≥': '>=', ' ': ' ', ' ': ' ', '✓': 'si'}


def _pdf_texto(s):
    s = ''.join(REEMPLAZOS_PDF.get(ch, ch) for ch in str(s))
    b = s.encode('cp1252', errors='replace')
    b = bytes(c if c >= 32 else 32 for c in b)
    b = b.replace(b'\\', b'\\\\').replace(b'(', b'\\(').replace(b')', b'\\)')
    return b.decode('latin-1')


def ancho_texto(s, tam, negrita=False):
    s = ''.join(REEMPLAZOS_PDF.get(ch, ch) for ch in str(s))
    total = sum(ANCHOS.get(ch, ANCHOS.get(ch.lower(), 556) if ch.isalpha() else 556) for ch in s)
    return total * tam / 1000.0 * (1.06 if negrita else 1.0)


def recortar(s, ancho, tam, negrita=False):
    s = str(s)
    if ancho_texto(s, tam, negrita) <= ancho:
        return s
    while s and ancho_texto(s + '…', tam, negrita) > ancho:
        s = s[:-1]
    return s + '…'


def envolver(s, ancho, tam, negrita=False):
    lineas, actual = [], ''
    for palabra in str(s).split():
        prueba = (actual + ' ' + palabra).strip()
        if ancho_texto(prueba, tam, negrita) <= ancho or not actual:
            actual = prueba
        else:
            lineas.append(actual)
            actual = palabra
    if actual:
        lineas.append(actual)
    return [recortar(l, ancho, tam, negrita) for l in lineas] or ['']


def _rgb(hexa):
    hexa = hexa.lstrip('#')
    return tuple(int(hexa[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


TINTA, TENUE, LINEA, ACENTO = _rgb('#17242a'), _rgb('#55656d'), _rgb('#c9d3d6'), _rgb('#0d6a73')


class PDF:
    ANCHO, ALTO = 612, 792          # hoja carta, en puntos

    def __init__(self, titulo):
        self.titulo = titulo
        self.paginas = []
        self.ops = None

    def pagina(self):
        self.ops = []
        self.paginas.append(self.ops)

    @staticmethod
    def _color(c, trazo=False):
        return '%.3f %.3f %.3f %s' % (c[0], c[1], c[2], 'RG' if trazo else 'rg')

    def texto(self, x, y, s, tam=9.0, negrita=False, color=TINTA, derecha=False, centro=False):
        if derecha:
            x -= ancho_texto(s, tam, negrita)
        elif centro:
            x -= ancho_texto(s, tam, negrita) / 2
        self.ops.append('BT %s /%s %.1f Tf %.2f %.2f Td (%s) Tj ET' % (
            self._color(color), 'F2' if negrita else 'F1', tam, x, y, _pdf_texto(s)))

    def linea(self, puntos, ancho=0.8, color=TINTA, guiones=None):
        if len(puntos) < 2:
            return
        op = ['q', self._color(color, True), '%.2f w' % ancho, '1 j']
        if guiones:
            op.append('[%s] 0 d' % ' '.join('%g' % g for g in guiones))
        op.append('%.2f %.2f m' % puntos[0])
        op += ['%.2f %.2f l' % p for p in puntos[1:]]
        op += ['S', 'Q']
        self.ops.append(' '.join(op))

    def rect(self, x, y, w, h, relleno=None, borde=None, ancho=0.5, opacidad=None):
        op = ['q']
        if opacidad is not None and relleno:
            relleno = tuple(1 - opacidad * (1 - c) for c in relleno)     # mezcla con blanco
        if relleno:
            op.append(self._color(relleno))
        if borde:
            op += [self._color(borde, True), '%.2f w' % ancho]
        op.append('%.2f %.2f %.2f %.2f re' % (x, y, w, h))
        op.append('B' if relleno and borde else 'f' if relleno else 'S')
        op.append('Q')
        self.ops.append(' '.join(op))

    def poligono(self, puntos, relleno):
        if len(puntos) < 3:
            return
        op = ['q', self._color(relleno), '%.2f %.2f m' % puntos[0]] + ['%.2f %.2f l' % p for p in puntos[1:]] + ['h f', 'Q']
        self.ops.append(' '.join(op))

    def bytes(self):
        objetos = [None, None]

        def agregar(o):
            objetos.append(o)
            return len(objetos)

        f1 = agregar('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>')
        f2 = agregar('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>')
        hijos = []
        for ops in self.paginas:
            flujo = '\n'.join(ops).encode('latin-1')
            c = agregar(b'<< /Length %d >>\nstream\n' % len(flujo) + flujo + b'\nendstream')
            hijos.append(agregar('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 %d 0 R '
                                 '/F2 %d 0 R >> >> /Contents %d 0 R >>' % (self.ANCHO, self.ALTO, f1, f2, c)))
        objetos[0] = '<< /Type /Catalog /Pages 2 0 R >>'
        objetos[1] = '<< /Type /Pages /Kids [%s] /Count %d >>' % (' '.join('%d 0 R' % k for k in hijos), len(hijos))
        info = agregar('<< /Title (%s) /Producer (Chamber monitor %s) >>' % (_pdf_texto(self.titulo), VERSION))
        salida = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
        posiciones = []
        for i, o in enumerate(objetos, 1):
            posiciones.append(len(salida))
            salida += b'%d 0 obj\n' % i + (o.encode('latin-1') if isinstance(o, str) else o) + b'\nendobj\n'
        xref = len(salida)
        salida += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objetos) + 1)
        for p in posiciones:
            salida += b'%010d 00000 n \n' % p
        salida += b'trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objetos) + 1, info, xref)
        return bytes(salida)


class Hoja:
    """Acomoda el contenido de arriba hacia abajo y abre páginas nuevas cuando hace falta."""
    MARGEN, ARRIBA, ABAJO = 42, 750, 52

    def __init__(self, pdf, pie):
        self.pdf = pdf
        self.pie = pie
        self.nueva()

    def nueva(self):
        self.pdf.pagina()
        self.y = self.ARRIBA
        n = len(self.pdf.paginas)
        self.pdf.texto(self.MARGEN, 26, self.pie, 7, color=TENUE)
        self.pdf.texto(self.pdf.ANCHO - self.MARGEN, 26, 'Page %d' % n, 7, color=TENUE, derecha=True)

    def espacio(self, alto):
        if self.y - alto < self.ABAJO:
            self.nueva()

    def titulo(self, s, tam=12, reservar=40):
        self.espacio(tam + 8 + reservar)        # que el título no se quede solo al final de la página
        self.y -= tam + 8
        self.pdf.texto(self.MARGEN, self.y, s, tam, negrita=True)
        self.y -= 6

    def parrafo(self, s, tam=8.5, color=TENUE):
        ancho = self.pdf.ANCHO - 2 * self.MARGEN
        for linea in envolver(s, ancho, tam):
            self.espacio(tam + 4)
            self.y -= tam + 3
            self.pdf.texto(self.MARGEN, self.y, linea, tam, color=color)

    def pares(self, pares):
        ancho_clave = 108
        ancho = self.pdf.ANCHO - 2 * self.MARGEN - ancho_clave
        for clave, valor in pares:
            lineas = envolver(valor, ancho, 8.5)
            alto = 11 * len(lineas) + 3
            self.espacio(alto)
            self.y -= 11
            self.pdf.texto(self.MARGEN, self.y, clave.upper(), 7, color=TENUE)
            for i, l in enumerate(lineas):
                self.pdf.texto(self.MARGEN + ancho_clave, self.y - 11 * i, l, 8.5)
            self.y -= 11 * (len(lineas) - 1) + 3
            self.pdf.linea([(self.MARGEN, self.y), (self.pdf.ANCHO - self.MARGEN, self.y)], 0.3, LINEA)

    def tabla(self, columnas, filas, vacio):
        if not filas:
            self.parrafo(vacio)
            return
        ancho_total = self.pdf.ANCHO - 2 * self.MARGEN
        pesos = [max(ancho_texto(c, 7, True), max(ancho_texto(str(f[i]), 8) for f in filas[:80])) + 10
                 for i, c in enumerate(columnas)]
        escala_ = ancho_total / sum(pesos)
        anchos = [p * escala_ for p in pesos]

        def cabecera():
            self.y -= 12
            x = self.MARGEN
            for c, w in zip(columnas, anchos):
                self.pdf.texto(x + 2, self.y, recortar(c.upper(), w - 4, 7, True), 7, negrita=True, color=TENUE)
                x += w
            self.y -= 4
            self.pdf.linea([(self.MARGEN, self.y), (self.MARGEN + ancho_total, self.y)], 0.5, LINEA)

        self.espacio(30)
        cabecera()
        for fila in filas:
            if self.y - 12 < self.ABAJO:
                self.nueva()
                cabecera()
            self.y -= 11
            x = self.MARGEN
            for v, w in zip(fila, anchos):
                self.pdf.texto(x + 2, self.y, recortar(v, w - 4, 8), 8)
                x += w
            self.y -= 2
            self.pdf.linea([(self.MARGEN, self.y), (self.MARGEN + ancho_total, self.y)], 0.2, LINEA)

    def grafica(self, filas, clave, clave_sp, unidad, tol, inicio, fin, segundos, desviaciones, huecos):
        datos = _datos_grafica(filas, clave, clave_sp, tol, segundos)
        if not datos:
            self.parrafo('There are no %s readings in this range.' % unidad)
            return
        alto = 170
        self.espacio(alto + 26)
        x0, x1 = self.MARGEN + 34, self.pdf.ANCHO - self.MARGEN
        y1 = self.y - 6
        y0 = y1 - alto
        a, b = datos['a'], datos['b']
        span = max(fin - inicio, 1)

        def X(t):
            return x0 + (min(max(t, inicio), fin) - inicio) / span * (x1 - x0)

        def Y(v):
            return y0 + (v - a) / (b - a) * (y1 - y0)

        for h0, h1, _ in huecos:
            self.pdf.rect(X(h0), y0, max(0.8, X(h1) - X(h0)), y1 - y0, relleno=_rgb('#9aa5ab'), opacidad=0.22)
        for d in desviaciones:
            if d['canal'] == clave and d.get('inicio') and d.get('fin'):
                self.pdf.rect(X(d['inicio']), y0, max(0.8, X(d['fin']) - X(d['inicio'])), y1 - y0,
                              relleno=_rgb(COLOR_DESV), opacidad=0.16)
        for m in datos['marcas']:
            y = Y(m)
            self.pdf.linea([(x0, y), (x1, y)], 0.3, LINEA)
            self.pdf.texto(x0 - 4, y - 2.5, '%g' % m, 7, color=TENUE, derecha=True)
        marcas, con_dia = marcas_tiempo(inicio, fin)
        for t in marcas:
            self.pdf.texto(X(t), y0 - 10, hora_corta(t, con_dia), 6.5, color=TENUE, centro=True)
        for s in datos['sp']:
            banda = [(X(t), Y(v + tol)) for t, v in s] + [(X(t), Y(v - tol)) for t, v in reversed(s)]
            self.pdf.poligono(banda, tuple(1 - 0.12 * (1 - c) for c in ACENTO))
            self.pdf.linea([(X(t), Y(v)) for t, v in s], 0.9, TENUE, guiones=(4, 3))
        for s in datos['pv']:
            self.pdf.linea([(X(t), Y(v)) for t, v in s], 1.1, ACENTO)
        self.pdf.rect(x0, y0, x1 - x0, y1 - y0, borde=LINEA, ancho=0.5)
        self.pdf.texto(self.MARGEN, y1 - 2, unidad, 7, color=TENUE)
        self.y = y0 - 22


def escribir_pdf(ruta, meta, a, filas):
    titulo = '%s · %s' % (meta['eqpt'], ', '.join(a['perfiles']) or meta.get('perfil') or 'prueba')
    pdf = PDF('Report ' + titulo)
    hoja = Hoja(pdf, 'Test report · %s · made %s · chamber monitor %s' % (meta['eqpt'], fecha_hora(meta['creado']), VERSION))
    pdf.texto(Hoja.MARGEN, hoja.y, 'TEST REPORT · CHAMBER MONITOR', 7.5, color=ACENTO)
    hoja.y -= 24
    pdf.texto(Hoja.MARGEN, hoja.y, titulo, 18, negrita=True)
    hoja.y -= 15
    pdf.texto(Hoja.MARGEN, hoja.y, '%s → %s · %s' % (fecha_hora(meta['inicio']), fecha_hora(meta['fin']),
                                                     duracion(meta['fin'] - meta['inicio'])), 9, color=TENUE)
    hoja.y -= 8
    hoja.pares(ficha(meta, a))
    tol = meta['tolerancia']
    hoja.titulo('Temperature', reservar=200)
    hoja.grafica(filas, 'temp', 'temp_sp', '°C', tol['temp'], meta['inicio'], meta['fin'], meta['segundos'],
                 a['desviaciones'], a['huecos'])
    if a['hay_hum']:
        hoja.titulo('Humidity', reservar=200)
        hoja.grafica(filas, 'hum', 'hum_sp', '%RH', tol['hum'], meta['inicio'], meta['fin'], meta['segundos'],
                     a['desviaciones'], a['huecos'])
    hoja.parrafo('Solid line: reading. Dashed: setpoint. Band: tolerance. Red: deviation. Gray: no data.', 7.5)
    for titulo_s, columnas, filas_t, vacio in secciones(meta, a):
        hoja.titulo(titulo_s, 10.5)
        hoja.tabla(columnas, filas_t, vacio)
    hoja.titulo('Where the data comes from', 10.5)
    hoja.parrafo(meta['leyenda'])
    with open(ruta + '.tmp', 'wb') as f:
        f.write(pdf.bytes())
    os.replace(ruta + '.tmp', ruta)


# ------------------------------------------------------------------ armar y guardar

def _base_nombre(eqpt, inicio, perfil):
    limpio = re.sub(r'[^A-Za-z0-9]+', '-', perfil or '').strip('-')[:30]
    return '%s_%s%s' % (re.sub(r'[^A-Za-z0-9_-]', '', eqpt)[:40], time.strftime('%Y-%m-%d_%H%M', time.localtime(inicio)),
                        ('_' + limpio) if limpio else '')


class Reportes:
    """Reportes de una cámara: los hace, los lista y dice dónde están."""

    def __init__(self, carpeta_camara):
        self.carpeta_camara = carpeta_camara
        self.carpeta = os.path.join(carpeta_camara, 'reportes')
        self.ruta_indice = os.path.join(self.carpeta, 'indice.json')

    def listar(self, maximo=30):
        try:
            with open(self.ruta_indice, encoding='utf-8') as f:
                lista = json.load(f)
        except (OSError, ValueError):
            return []
        return list(reversed(lista))[:maximo] if isinstance(lista, list) else []

    def ruta(self, nombre):
        if not ARCHIVO.match(nombre or ''):
            return None
        r = os.path.join(self.carpeta, nombre)
        return r if os.path.isfile(r) else None

    def generar(self, cam_conf, desde, hasta, segundos, leer_cada, tolerancia, wrs=None, motivo='', perfil=None,
                empezo_antes=False, en_curso=False, sin_ultimo=False):
        if hasta <= desde:
            raise ErrorReporte('The end of the report must be after the start.')
        if hasta - desde > MAX_DIAS * 86400:
            raise ErrorReporte('A report can cover up to %d days.' % MAX_DIAS)
        filas = leer_filas(self.carpeta_camara, desde, hasta)
        if sin_ultimo:                          # el renglón de "hasta" ya es después de que paró
            filas = [f for f in filas if f['t'] < hasta]
        if not filas:
            raise ErrorReporte('There are no saved rows between %s and %s.' % (fecha_hora(desde), fecha_hora(hasta)))
        eventos = leer_eventos(self.carpeta_camara, desde, hasta)
        a = analizar(filas, desde, hasta, tolerancia, segundos, eventos)
        meta = {'eqpt': cam_conf['eqpt'], 'nombre': cam_conf.get('nombre', ''), 'ubicacion': cam_conf.get('ubicacion', ''),
                'inicio': desde, 'fin': hasta, 'perfil': perfil or (a['perfiles'][0] if a['perfiles'] else ''),
                'empezo_antes': empezo_antes, 'en_curso': en_curso, 'creado': time.time(), 'motivo': motivo,
                'tolerancia': {k: tolerancia.get(k) for k in ('temp', 'hum', 'minutos', 'origen')},
                'wrs': [{k: w.get(k) for k in ('clave', 'titulo', 'tecnico', 'contacto', 'url')} for w in (wrs or [])],
                'segundos': segundos,
                'leyenda': ('Summary made by the chamber monitor from what it read from the controller: one reading '
                            'every %d s and one saved row every %d s. It is a supporting summary; if the test '
                            'procedure requires the controller\'s record, that is still the one that counts.'
                            % (leer_cada, segundos))}
        os.makedirs(self.carpeta, exist_ok=True)
        base = _base_nombre(meta['eqpt'], desde, meta['perfil'])
        nombre, n = base, 1
        while any(os.path.exists(os.path.join(self.carpeta, nombre + ext)) for ext in ('.html', '.pdf', '.csv')):
            n += 1
            nombre = '%s_%d' % (base, n)
        rutas = {ext: os.path.join(self.carpeta, nombre + '.' + ext) for ext in ('html', 'pdf', 'csv')}
        escribir_csv(rutas['csv'], filas)
        escribir_html(rutas['html'], meta, a, filas)
        escribir_pdf(rutas['pdf'], meta, a, filas)
        registro = {k: meta[k] for k in ('eqpt', 'inicio', 'fin', 'perfil', 'creado', 'motivo', 'empezo_antes', 'en_curso')}
        registro.update(id=nombre, wrs=[w['clave'] for w in meta['wrs']], resumen=resumen_corto(a),
                        archivos={ext: nombre + '.' + ext for ext in rutas}, tolerancia=meta['tolerancia'])
        lista = list(reversed(self.listar(10000)))
        lista.append(registro)
        with open(self.ruta_indice + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(lista[-500:], f, ensure_ascii=False)
        os.replace(self.ruta_indice + '.tmp', self.ruta_indice)
        return registro

    def generar_ultima(self, cam_conf, segundos, leer_cada, tolerancia, wrs=None, motivo='', hasta=None, termino=False):
        """termino=True: la prueba acaba de terminar aunque el último renglón guardado todavía diga que corría."""
        v = ventana_ultima_prueba(self.carpeta_camara, hasta)
        if not v:
            raise ErrorReporte('I did not find a test in the history of the last 14 days.')
        fin = v['fin'] if not v['en_curso'] else (hasta or time.time())
        return self.generar(cam_conf, v['inicio'], max(fin, v['inicio'] + 1), segundos, leer_cada, tolerancia, wrs,
                            motivo, v['perfil'], v['empezo_antes'], v['en_curso'] and not termino,
                            sin_ultimo=not v['en_curso'])
