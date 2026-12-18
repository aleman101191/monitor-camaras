#!/usr/bin/env python3
"""
Monitor de cámaras de temperatura.

Lee cada cámara de camaras.json cada pocos segundos, guarda una línea por minuto en la carpeta
"datos" y muestra todo en una página web que cualquiera conectado a la misma red puede abrir.
Además (si se configura con --configurar): lee de Jira el WR y el técnico de cada cámara, manda
avisos por Teams, lleva una fila de espera, calcula el uso de cada cámara, avisa desviaciones y
hace el reporte de cada prueba.

Lo que puede cambiar algo está apagado o en simulacro de fábrica:
  - Control de perfiles desde la app (control.py): apagado hasta prenderlo en la Raspberry y en cada cámara.
  - Jira automático (jira_acciones.py): en simulacro, solo anota lo que haría.
Las lecturas (controladores.py) y las consultas a Jira (jira_lectura.py) siguen siendo de solo lectura.

  python3 monitor_camaras.py                         prende el monitor
  python3 monitor_camaras.py --configurar            Jira, Teams, PIN, respaldo, control y Jira automático
  python3 monitor_camaras.py --usuarios              quién puede mandar órdenes a los perfiles desde la página
  python3 monitor_camaras.py --probar-avisos         manda un mensaje de prueba por Teams
  python3 monitor_camaras.py --una-vez               lee una vez cada cámara, lo muestra y sale
  python3 monitor_camaras.py --programas EQPT-5394   baja por FTP los programas guardados (solo lectura)
  python3 monitor_camaras.py --servicio              muestra el archivo para que arranque solo

Solo usa lo que ya trae Python 3; no hay que instalar nada.
"""
import argparse
import collections
import csv
import datetime
import errno
import getpass
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import control as CTL
import controladores as C
import desviacion as DV
import fila as F
import jira_acciones as JA
import jira_lectura as J
import reporte as R
import uso as U

VERSION = '2.1'
AQUI = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(AQUI, 'web')
FOTOS = os.path.join(WEB, 'fotos')   # web/fotos/EQPT-xxxx.jpg: la foto de cada cámara
TIPOS_FOTO = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp'}
MAX_FOTO = 15 * 1024 * 1024
LOGOS = (('logo.svg', 'image/svg+xml'), ('logo.png', 'image/png'), ('logo.jpg', 'image/jpeg'), ('logo.webp', 'image/webp'))
SECRETOS = os.path.join(AQUI, 'secretos')
RUTA_INTEGRACIONES = os.path.join(AQUI, 'integraciones.json')
HORAS_EN_MEMORIA = 48
CAMPOS_CSV = ['fecha_hora', 'conexion', 'estado', 'temp_c', 'temp_sp_c', 'hum_pct', 'hum_sp_pct', 'perfil',
              'paso', 'transcurrido_paso', 'restante_paso', 'alarma', 'alarmas', 'error', 'estado_codigo']
EQPT_VALIDO = re.compile(r'^[A-Za-z0-9_-]{1,40}$')
ARCHIVO_DESCARGABLE = re.compile(r'^(\d{4}-\d{2}-\d{2}|eventos|respuestas)\.csv$')
DIA_CSV = re.compile(r'^(\d{4}-\d{2}-\d{2})\.csv$')
ARCHIVOS_WEB = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
}
CORREO_ENCARGADO = 'alvaro.valenzuela@chamberlain.com'
CORREO_RESPONSABLE = 'luis.aleman@chamberlain.com'


def buscar_foto(eqpt):
    """Busca web/fotos/<EQPT>.jpg (o .jpeg, .png, .webp, sin importar mayúsculas). Devuelve (ruta, tipo) o (None, None)."""
    try:
        nombres = os.listdir(FOTOS)
    except OSError:
        return None, None
    for nombre in sorted(nombres):
        base, ext = os.path.splitext(nombre)
        if base.lower() == eqpt.lower() and ext.lower() in TIPOS_FOTO:
            ruta = os.path.join(FOTOS, nombre)
            if os.path.isfile(ruta):
                return ruta, TIPOS_FOTO[ext.lower()]
    return None, None


def url_foto(eqpt):
    """Dirección de la foto para la página; cambia sola cuando se reemplaza el archivo."""
    ruta, _tipo = buscar_foto(eqpt)
    if not ruta:
        return None
    try:
        return '/foto/%s?v=%d' % (eqpt, int(os.path.getmtime(ruta)))
    except OSError:
        return None


def log(texto):
    print('%s  %s' % (datetime.datetime.now().strftime('%H:%M:%S'), texto), flush=True)


def salir(texto):
    print('\n' + texto + '\n', file=sys.stderr, flush=True)
    sys.exit(2)


def fecha_hora(t):
    return datetime.datetime.fromtimestamp(t).strftime('%Y-%m-%d %H:%M:%S')


def lapso(seg):
    if seg is None:
        return ''
    seg = int(seg)
    return '%d:%02d:%02d' % (seg // 3600, seg % 3600 // 60, seg % 60)


def con_dos(v):
    return '' if v is None else '%.2f' % v


def flotante_o_nada(texto):
    try:
        v = float(texto)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def limpio(obj):
    """Cambia números no válidos (NaN, infinito) por None para que el JSON siempre sea válido."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: limpio(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [limpio(v) for v in obj]
    return obj


def describir(lectura):
    if lectura['conexion'] != 'ok':
        return 'Offline: %s' % lectura['error']
    texto = lectura['estado_texto']
    if lectura['alarma']:
        texto += ' · ALARM: ' + '; '.join(lectura['alarmas'])
    return texto


def texto_desviacion(ev):
    canal = 'temperature' if ev['canal'] == 'temp' else 'humidity'
    unidad = '°C' if ev['canal'] == 'temp' else '%RH'
    if ev['tipo'] == 'inicio' and ev.get('motivo') == 'did not reach the condition':
        return 'The %s has not reached the setpoint: %s %s with setpoint %s (tolerance ±%g)' % (
            canal, con_uno(ev.get('valor')), unidad, con_uno(ev.get('sp')), ev['tolerancia'])
    if ev['tipo'] == 'inicio':
        return '%s deviation: %s %s with setpoint %s (tolerance ±%g, %d min in a row)' % (
            canal, con_uno(ev.get('valor')), unidad, con_uno(ev.get('sp')), ev['tolerancia'], ev['minutos_tolerancia'])
    return '%s deviation ended: %s (lasted %s min, max %+.1f %s)' % (
        canal, ev.get('motivo') or '', ev.get('minutos'), ev.get('max_dif') or 0, unidad)


def con_uno(v):
    return '?' if v is None else '%.1f' % v


def hora_de(valor):
    """'2026-10-09T14:30' (como lo manda la página) o segundos -> segundos desde 1970."""
    if isinstance(valor, (int, float)) and math.isfinite(valor):
        return float(valor)
    texto = str(valor or '').strip().replace('T', ' ')
    for formato in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return time.mktime(datetime.datetime.strptime(texto, formato).timetuple())
        except ValueError:
            continue
    raise ValueError('Write the date and time like 2026-10-09 14:30.')


def escribir_json(ruta, datos, privado=False):
    tmp = ruta + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)
    if privado:
        os.chmod(tmp, 0o600)
    os.replace(tmp, ruta)


def leer_json(ruta, de_fabrica=None):
    try:
        with open(ruta, encoding='utf-8-sig') as f:
            return json.load(f)
    except (OSError, ValueError):
        return de_fabrica


# ------------------------------------------------------------------ una cámara

class Camara:
    def __init__(self, conf, carpeta_datos, leer_cada, guardar_cada, espera):
        self.conf = conf
        self.eqpt = conf['eqpt']
        self.leer_cada = leer_cada
        self.guardar_cada = guardar_cada
        self.espera = espera
        self.carpeta = os.path.join(carpeta_datos, self.eqpt)
        self.lock = threading.Lock()
        self.ultima = None
        self.ultima_buena = None
        self.historial = collections.deque()
        self.eventos = collections.deque(maxlen=200)
        self.stats = {'lecturas_ok': 0, 'errores': 0, 'ultima_ok': None, 'ultimo_error': None,
                      'ultimo_error_texto': None, 'desde': time.time()}
        self.jira = None
        self.jira_error = None
        self.avisador = None
        self._uso_cache = {}
        self._ultimo_guardado = 0.0
        self._anterior = None
        self._aviso_disco = False
        self.ultimo_ciclo = time.time()          # lo revisa el vigilante
        self.limite_trabada = max(180.0, 10 * leer_cada + 20 * espera)
        os.makedirs(self.carpeta, exist_ok=True)
        self.rastreador = U.RastreadorRespuesta(self.carpeta)
        self.desviacion = DV.Desviacion(conf, self.carpeta)
        self.reportes = R.Reportes(self.carpeta)
        self._cargar_historial()
        self._cargar_eventos()

    def capacidad(self):
        return F.capacidad(self.conf)

    def jira_info(self):
        with self.lock:
            return self.jira

    # --- lectura
    def leer(self):
        t = time.time()
        try:
            lectura = C.leer(self.conf, self.espera)
            lectura.update(conexion='ok', error=None)
        except C.ErrorCamara as exc:
            lectura = C.nueva_lectura('')
            lectura.update(conexion='error', error=str(exc), estado='sin_conexion', estado_texto='Offline')
        except Exception as exc:           # nunca se detiene por un error inesperado
            lectura = C.nueva_lectura('')
            lectura.update(conexion='error', error='Unexpected error: %s' % exc,
                           estado='sin_conexion', estado_texto='Offline')
        lectura['hora'] = t
        with self.lock:
            if lectura['conexion'] == 'ok':
                self.stats['lecturas_ok'] += 1
                self.stats['ultima_ok'] = t
                self.ultima_buena = lectura
            else:
                self.stats['errores'] += 1
                self.stats['ultimo_error'] = t
                self.stats['ultimo_error_texto'] = lectura['error']
            self.ultima = lectura
        self._revisar_cambios(lectura)
        if t - self._ultimo_guardado >= self.guardar_cada - 0.5:
            self._guardar(lectura)
            self._ultimo_guardado = t
        medicion = self.rastreador.alimentar(lectura)
        desviaciones = []
        try:
            desviaciones = self.desviacion.alimentar(lectura)
        except Exception as exc:           # un error en la alarma de desviación no detiene las lecturas
            log('%s  Error in the deviation alarm: %s' % (self.eqpt, exc))
        for ev in desviaciones:
            self.agregar_evento(texto_desviacion(ev))
        if self.avisador is not None:
            try:
                self.avisador.al_leer(self, lectura)
                if medicion:
                    self.avisador.respuesta(self, medicion)
                for ev in desviaciones:
                    self.avisador.desviacion(self, ev)
            except Exception as exc:       # un error en los avisos no detiene las lecturas
                log('%s  Error while checking alerts: %s' % (self.eqpt, exc))
        return lectura

    def agregar_evento(self, texto, t=None):
        t = t or time.time()
        with self.lock:
            self.eventos.append({'hora': t, 'texto': texto})
        log('%s  %s' % (self.eqpt, texto))
        self._escribir_evento(t, texto)

    def _escribir_evento(self, t, texto):
        ruta = os.path.join(self.carpeta, 'eventos.csv')
        nueva = not os.path.exists(ruta)
        try:
            with open(ruta, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                w = csv.writer(f)
                if nueva:
                    w.writerow(['fecha_hora', 'evento'])
                w.writerow([fecha_hora(t), texto])
        except OSError as exc:
            self._avisar_disco(exc)

    # --- eventos: cada cambio de conexión, estado o alarma
    def _revisar_cambios(self, l):
        clave = (l['conexion'], l['estado'], l['alarma'], tuple(l['alarmas']) if l['alarma'] else ())
        if clave == self._anterior:
            return
        primero = self._anterior is None
        self._anterior = clave
        texto = ('Monitor started: ' if primero else '') + describir(l)
        with self.lock:
            self.eventos.append({'hora': l['hora'], 'texto': texto})
        log('%s  %s' % (self.eqpt, texto))
        self._escribir_evento(l['hora'], texto)

    # --- historial
    def _guardar(self, l):
        dia = datetime.datetime.fromtimestamp(l['hora']).strftime('%Y-%m-%d')
        ruta = os.path.join(self.carpeta, dia + '.csv')
        nueva = not os.path.exists(ruta)
        fila = {
            'fecha_hora': fecha_hora(l['hora']),
            'conexion': 'ok' if l['conexion'] == 'ok' else 'sin conexión',
            'estado': l['estado_texto'],
            'temp_c': con_dos(l['temp']), 'temp_sp_c': con_dos(l['temp_sp']),
            'hum_pct': con_dos(l['hum']), 'hum_sp_pct': con_dos(l['hum_sp']),
            'perfil': l['perfil'] or '',
            'paso': '' if l['paso'] is None else l['paso'],
            'transcurrido_paso': lapso(l['transcurrido_paso_s']),
            'restante_paso': lapso(l['restante_paso_s']),
            'alarma': 'sí' if l['alarma'] else 'no',
            'alarmas': '; '.join(l['alarmas']),
            'error': l['error'] or '',
            'estado_codigo': l['estado'],
        }
        campos = CAMPOS_CSV
        if not nueva:
            # Los archivos de la versión anterior no traen todas las columnas: se respeta su encabezado
            try:
                with open(ruta, newline='', encoding='utf-8-sig') as f:
                    encabezado = next(csv.reader(f), None)
                if encabezado:
                    campos = encabezado
            except (OSError, csv.Error, UnicodeDecodeError):
                pass
        try:
            with open(ruta, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                w = csv.DictWriter(f, fieldnames=campos, extrasaction='ignore')
                if nueva:
                    w.writeheader()
                w.writerow(fila)
        except OSError as exc:
            self._avisar_disco(exc)
        punto = {'t': l['hora'], 'temp': l['temp'], 'temp_sp': l['temp_sp'], 'hum': l['hum'], 'hum_sp': l['hum_sp']}
        with self.lock:
            self.historial.append(punto)
            limite = time.time() - HORAS_EN_MEMORIA * 3600
            while self.historial and self.historial[0]['t'] < limite:
                self.historial.popleft()

    def _avisar_disco(self, exc):
        if not self._aviso_disco:
            log('%s  Could not save to %s: %s' % (self.eqpt, self.carpeta, exc))
            self._aviso_disco = True

    def _cargar_historial(self):
        limite = time.time() - HORAS_EN_MEMORIA * 3600
        hoy = datetime.date.today()
        for dias in (2, 1, 0):
            ruta = os.path.join(self.carpeta, (hoy - datetime.timedelta(days=dias)).strftime('%Y-%m-%d') + '.csv')
            if not os.path.exists(ruta):
                continue
            try:
                with open(ruta, newline='', encoding='utf-8-sig') as f:
                    for fila in csv.DictReader(f):
                        try:
                            t = time.mktime(datetime.datetime.strptime(fila['fecha_hora'], '%Y-%m-%d %H:%M:%S').timetuple())
                        except (KeyError, TypeError, ValueError):
                            continue
                        if t >= limite:
                            self.historial.append({
                                't': t, 'temp': flotante_o_nada(fila.get('temp_c')),
                                'temp_sp': flotante_o_nada(fila.get('temp_sp_c')),
                                'hum': flotante_o_nada(fila.get('hum_pct')),
                                'hum_sp': flotante_o_nada(fila.get('hum_sp_pct'))})
            except (OSError, csv.Error, UnicodeDecodeError):
                continue

    def _cargar_eventos(self):
        ruta = os.path.join(self.carpeta, 'eventos.csv')
        if not os.path.exists(ruta):
            return
        try:
            with open(ruta, newline='', encoding='utf-8-sig') as f:
                for fila in csv.DictReader(f):
                    try:
                        t = time.mktime(datetime.datetime.strptime(fila['fecha_hora'], '%Y-%m-%d %H:%M:%S').timetuple())
                    except (KeyError, TypeError, ValueError):
                        continue
                    self.eventos.append({'hora': t, 'texto': fila.get('evento', '')})
        except (OSError, csv.Error, UnicodeDecodeError):
            pass

    # --- uso
    def uso(self, dias):
        guardado = self._uso_cache.get(dias)
        if guardado and time.time() - guardado[0] < 300:
            return guardado[1]
        datos = U.uso_por_dia(self.carpeta, dias, self.guardar_cada)
        self._uso_cache[dias] = (time.time(), datos)
        return datos

    def resumen_uso(self, dias):
        return U.resumen_uso(self.uso(dias))

    # --- lo que ve la página
    def jira_resumen(self):
        info = self.jira_info()
        if not info:
            return {'error': self.jira_error} if self.jira_error else None
        return {
            'estado': info.get('estado'), 'proxima_cal': info.get('proxima_cal'), 'url': info.get('url'),
            'responsable': info.get('responsable'), 'hora': info.get('hora'), 'error': self.jira_error,
            'wrs': [{k: w.get(k) for k in ('clave', 'titulo', 'estado', 'tecnico', 'contacto', 'est_inicio', 'est_fin',
                                          'vence', 'url', 'condiciones')} for w in info.get('wrs', [])],
        }

    def resumen(self, con_detalle=False):
        with self.lock:
            l = dict(self.ultima) if self.ultima else None
            buena = self.ultima_buena
            stats = dict(self.stats)
            eventos = list(self.eventos)[-40:] if con_detalle else None
        c = self.conf
        r = {'eqpt': self.eqpt, 'nombre': c.get('nombre', ''), 'ubicacion': c.get('ubicacion', ''),
             'tipo': c['tipo'], 'ip': c['ip'], 'puerto': c['puerto'], 'humedad': c.get('humedad', True),
             'capacidad': self.capacidad(), 'lectura': None, 'ultima_buena': None,
             'jira': self.jira_resumen(), 'uso_7': self.resumen_uso(7).get('porcentaje_uso'),
             'desviacion': self.desviacion.resumen(), 'control_app': bool(c.get('control')),
             'foto': url_foto(self.eqpt)}
        if l:
            if not con_detalle:
                l.pop('diagnostico', None)
            r['lectura'] = l
            if l['conexion'] != 'ok' and buena:
                r['ultima_buena'] = {k: buena.get(k) for k in
                                     ('hora', 'temp', 'temp_sp', 'hum', 'hum_sp', 'estado_texto', 'perfil', 'paso')}
        if con_detalle:
            r['estadisticas'] = stats
            r['eventos'] = list(reversed(eventos))
            r['config'] = {'unit_id': c.get('unit_id', 1), 'orden_palabras': c.get('orden_palabras', 'auto'),
                           'tiempo_30059': c.get('tiempo_30059', 'por confirmar'),
                           'leer_cada_segundos': self.leer_cada, 'guardar_cada_segundos': self.guardar_cada}
            r['respuestas'] = list(reversed(self.rastreador.historial(20)))
            r['reportes'] = self.reportes.listar(12)
        return r

    def serie(self, horas):
        limite = time.time() - horas * 3600
        with self.lock:
            puntos = [p for p in self.historial if p['t'] >= limite]
        return [[round(p['t']), p['temp'], p['temp_sp'], p['hum'], p['hum_sp']] for p in puntos]

    def archivos(self):
        lista = []
        try:
            nombres = sorted(os.listdir(self.carpeta), reverse=True)
        except OSError:
            return lista
        for nombre in nombres:
            if ARCHIVO_DESCARGABLE.match(nombre):
                ruta = os.path.join(self.carpeta, nombre)
                if os.path.isfile(ruta):
                    lista.append({'nombre': nombre, 'bytes': os.path.getsize(ruta)})
        return lista

    def limpiar(self, conservar_meses):
        if not conservar_meses or conservar_meses <= 0:
            return 0
        limite = datetime.date.today() - datetime.timedelta(days=int(conservar_meses * 30.5))
        borrados = 0
        for nombre in os.listdir(self.carpeta):
            m = DIA_CSV.match(nombre)
            if not m:
                continue
            try:
                dia = datetime.datetime.strptime(m.group(1), '%Y-%m-%d').date()
            except ValueError:
                continue
            if dia < limite:
                try:
                    os.remove(os.path.join(self.carpeta, nombre))
                    borrados += 1
                except OSError:
                    pass
        return borrados


def ciclo(cam, detener, retraso):
    detener.wait(retraso)
    while not detener.is_set():
        inicio = time.time()
        try:
            cam.leer()
        except Exception as exc:           # un error inesperado no apaga la lectura de la cámara
            log('%s  Unexpected error while reading: %s' % (cam.eqpt, exc))
        cam.ultimo_ciclo = time.time()
        detener.wait(max(1.0, cam.leer_cada - (time.time() - inicio)))


# ------------------------------------------------------------------ vigilante

def avisar_systemd(mensaje):
    """Le dice a systemd que el monitor sigue vivo (solo si corre como servicio con WatchdogSec)."""
    destino = os.environ.get('NOTIFY_SOCKET')
    if not destino:
        return False
    if destino.startswith('@'):
        destino = '\0' + destino[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(destino)
            s.sendall(mensaje.encode('ascii'))
        return True
    except OSError:
        return False


_SIN_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pagina_contesta(url, espera=15):
    try:
        with _SIN_PROXY.open(url, timeout=espera) as r:
            return r.status == 200
    except Exception:
        return False


def leer_marca(ruta):
    """Cómo terminó la vez anterior: None si fue normal, o lo que se sabe de la interrupción."""
    marca = leer_json(ruta, None)
    if not isinstance(marca, dict) or marca.get('limpio', True):
        return None
    return {'vivo': marca.get('vivo'), 'motivo': marca.get('motivo')}


def escribir_marca(ruta, **datos):
    try:
        escribir_json(ruta, datos)
    except OSError:
        pass


VIGILAR_CADA = 20           # segundos entre revisiones (systemd espera una señal antes de 180 s)
AVISO_REINICIO_TRAS = 120   # segundos: se espera a que el reloj de la Raspberry ya esté al día
ESPERA_REINICIO = 30        # segundos que se espera al reinicio normal antes de forzarlo


def vigilante(monitor, detener, url_salud, ruta_marca, interrupcion):
    """Revisa cada 20 s que las lecturas avancen y que la página conteste.
    Si algo se trabó, reinicia el monitor. Si corre como servicio, systemd también lo vigila."""
    arranque = time.monotonic()
    inicio = time.time()
    fallas_web = 0
    ultima_marca = time.time()
    ultimo_error = None
    avisar_systemd('READY=1')
    while not detener.wait(VIGILAR_CADA):
        problema = None
        try:
            ahora = time.time()
            trabadas = [c for c in monitor.camaras if ahora - c.ultimo_ciclo > c.limite_trabada]
            if trabadas:
                problema = 'the reading of %s had not moved for %d s' % (
                    ', '.join(c.eqpt for c in trabadas), max(ahora - c.ultimo_ciclo for c in trabadas))
            elif pagina_contesta(url_salud):
                fallas_web = 0
            else:
                fallas_web += 1
                if fallas_web >= 3:
                    problema = 'the page had not answered for more than a minute'
            if not problema and ahora - ultima_marca >= 300 and not detener.is_set():
                ultima_marca = ahora
                escribir_marca(ruta_marca, limpio=False, inicio=inicio, vivo=ahora, pid=os.getpid())
            if not problema and interrupcion and time.monotonic() - arranque >= AVISO_REINICIO_TRAS:
                if monitor.avisador is not None:
                    monitor.avisador.aviso_reinicio(interrupcion, time.time() - (time.monotonic() - arranque))
                interrupcion = None
        except Exception as exc:           # un error del vigilante no debe tumbar al monitor
            if str(exc) != ultimo_error:
                log('Watchdog: error while checking: %s' % exc)
            ultimo_error = str(exc)
        if problema:
            log('Watchdog: %s. Restarting the monitor.' % problema)
            monitor.motivo_reinicio = problema
            monitor.reiniciar.set()
            if detener.wait(ESPERA_REINICIO):
                return
            log('Watchdog: the normal restart did not finish; forced restart.')
            escribir_marca(ruta_marca, limpio=False, vivo=time.time(), motivo=problema)
            os.execv(sys.executable, [sys.executable] + sys.argv)
        avisar_systemd('WATCHDOG=1')


class Monitor:
    def __init__(self, conf, camaras_conf, integraciones, espera, ruta_config):
        self.conf = conf
        self.ruta_config = ruta_config
        self.integraciones = integraciones
        self.titulo = conf.get('titulo', 'Test lab')
        self.leer_cada = max(2.0, float(conf.get('leer_cada_segundos', 10)))
        self.guardar_cada = max(10.0, float(conf.get('guardar_cada_segundos', 60)))
        carpeta = conf.get('carpeta_datos', 'datos')
        self.carpeta_datos = carpeta if os.path.isabs(carpeta) else os.path.join(AQUI, carpeta)
        os.makedirs(self.carpeta_datos, exist_ok=True)
        self.camaras = [Camara(c, self.carpeta_datos, self.leer_cada, self.guardar_cada, espera) for c in camaras_conf]
        self.por_eqpt = {c.eqpt: c for c in self.camaras}
        self.fila = F.Fila(os.path.join(self.carpeta_datos, 'fila.json'))
        self.jira = None
        self.jira_cuenta = None
        jc = integraciones.get('jira') or {}
        token = leer_secreto(jc.get('token_archivo', 'secretos/jira_token.txt'))
        # "jira": false o "avisos": false en camaras.json los apaga; "avisos": "responsable" manda todo solo al
        # responsable del monitor (así se practica con el simulador sin molestar a nadie)
        self.usa_jira = conf.get('jira', True) is not False
        self.usa_avisos = conf.get('avisos', True) is not False
        self.solo_responsable = conf.get('avisos') == 'responsable'
        if self.usa_jira and jc.get('activo', True) and jc.get('correo') and token:
            self.jira = J.Jira(jc.get('url_base') or J.SITIO, jc['correo'], token)
            self.jira_cuenta = jc['correo']
        self.jira_cada = max(2, int(jc.get('cada_minutos', 10))) * 60
        self._wr_cache = {}
        # El avisador sigue cada prueba (para el reporte y Jira) aunque no mande mensajes
        import avisos
        # The buttons in the alerts must open this same monitor. The practice monitor (simulator) runs on
        # another port (8081), so its buttons point there instead of the real monitor on 8080.
        integ_botones = integraciones
        puerto_propio = int(conf.get('puerto_web', 8080))
        url_botones = (integraciones.get('url_monitor') or 'http://camaras-pi.local:8080').rstrip('/')
        if puerto_propio != 8080 and url_botones.endswith(':8080'):
            integ_botones = dict(integraciones, url_monitor=url_botones[:-len(':8080')] + ':%d' % puerto_propio)
        self.avisador = avisos.Avisador(integ_botones, AQUI, self.carpeta_datos, self, log, enviar=self.usa_avisos,
                                        forzar_prueba=self.solo_responsable)
        for cam in self.camaras:
            cam.avisador = self.avisador
        self.control = CTL.Control(integraciones, self.carpeta_datos, self, log)
        token_escritura = leer_secreto(jc.get('token_escritura_archivo', 'secretos/jira_token_escritura.txt')) or token
        self.jira_acciones = JA.AccionesJira(integ_botones if self.usa_jira else {'jira': {'escritura': 'apagado'}},
                                             token_escritura, self.carpeta_datos, log)
        self.conservar_meses = (integraciones.get('limpieza') or {}).get('conservar_meses', 24)
        self.ajustes = integraciones.get('ajustes') or {}
        self._fallas_pin = []
        self.reiniciar = threading.Event()
        self.motivo_reinicio = None        # None = reinicio pedido desde Ajustes
        self._candados_reporte = {}        # un reporte a la vez por cámara

    def camara(self, eqpt):
        return self.por_eqpt.get(eqpt)

    def estado(self):
        return {'ahora': time.time(), 'version': VERSION, 'titulo': self.titulo,
                'leer_cada_segundos': self.leer_cada, 'camaras': [c.resumen(False) for c in self.camaras],
                'fila_abiertas': len(self.fila.listar()),
                'control': [c.eqpt for c in self.camaras if self.control.motivo_apagado(c) is None]}

    # --- Jira (solo lectura)
    def refrescar_jira(self):
        if self.jira is None:
            return
        for cam in self.camaras:
            try:
                info = self.jira.info_camara(cam.eqpt)
                with cam.lock:
                    cam.jira = info
                if cam.jira_error:
                    log('%s  Jira is answering again.' % cam.eqpt)
                cam.jira_error = None
            except J.ErrorJira as exc:
                if cam.jira_error != str(exc):
                    log('%s  Jira: %s' % (cam.eqpt, exc))
                cam.jira_error = str(exc)
            except Exception as exc:
                cam.jira_error = 'Unexpected error reading Jira: %s' % exc

    def wr(self, clave):
        if self.jira is None:
            raise J.ErrorJira('Jira is not set up in the monitor. Run --configurar.')
        clave = clave.strip().upper()
        guardado = self._wr_cache.get(clave)
        if guardado and time.time() - guardado[0] < 300:
            return guardado[1]
        datos = self.jira.wr(clave)
        self._wr_cache[clave] = (time.time(), datos)
        return datos

    # --- reportes (propuesta A)
    def hacer_reporte(self, cam, motivo='', hasta=None, desde=None, termino=False):
        candado = self._candados_reporte.setdefault(cam.eqpt, threading.Lock())
        if not candado.acquire(timeout=60 if termino else 0.1):
            raise R.ErrorReporte('A report for %s is already being made. Wait a few seconds.' % cam.eqpt)
        try:
            tol = cam.desviacion.tolerancia_reporte()
            wrs = (cam.jira_info() or {}).get('wrs', [])
            if desde is None:
                return cam.reportes.generar_ultima(cam.conf, cam.guardar_cada, cam.leer_cada, tol, wrs, motivo, hasta, termino)
            return cam.reportes.generar(cam.conf, desde, hasta, cam.guardar_cada, cam.leer_cada, tol, wrs, motivo)
        finally:
            candado.release()

    # --- planeación
    def planeacion(self):
        solicitudes = self.fila.listar()
        camaras = []
        for cam in self.camaras:
            r = cam.resumen(False)
            r['siguiente'] = self.fila.siguiente_para(cam.eqpt, cam.capacidad())
            r['uso_semana'] = cam.resumen_uso(7)
            camaras.append(r)
        return {'ahora': time.time(), 'camaras': camaras, 'fila': solicitudes}

    # --- tareas de mantenimiento
    def mantenimiento(self, detener):
        ultimo_jira = 0
        limpieza_hecha = None
        detener.wait(5)
        while not detener.is_set():
            if self.jira is not None and time.time() - ultimo_jira >= self.jira_cada:
                ultimo_jira = time.time()
                self.refrescar_jira()
            if self.avisador is not None:
                try:
                    self.avisador.tarea_programada()
                except Exception as exc:
                    log('Error in a scheduled alert task: %s' % exc)
                try:
                    self.avisador.estado_periodico()
                except Exception as exc:
                    log('Error sending the status to SharePoint: %s' % exc)
            ahora = datetime.datetime.now()
            if ahora.hour == 3 and limpieza_hecha != ahora.date():
                limpieza_hecha = ahora.date()
                total = sum(c.limpiar(self.conservar_meses) for c in self.camaras)
                if total:
                    log('Cleanup: deleted %d files older than %s months.' % (total, self.conservar_meses))
            detener.wait(30)

    # --- PIN de ajustes
    def pin_correcto(self, pin):
        ahora = time.time()
        self._fallas_pin = [t for t in self._fallas_pin if ahora - t < 600]
        if len(self._fallas_pin) >= 5:
            raise PermissionError('Too many attempts with a wrong PIN. Wait a few minutes.')
        sal, esperado = self.ajustes.get('pin_sal'), self.ajustes.get('pin_hash')
        if not sal or not esperado:
            raise PermissionError('There is no settings PIN. Set it on the Raspberry Pi with: python3 monitor_camaras.py --configurar')
        calculado = hashlib.pbkdf2_hmac('sha256', str(pin or '').encode('utf-8'), bytes.fromhex(sal), 200000).hex()
        if not hmac.compare_digest(calculado, esperado):
            self._fallas_pin.append(ahora)
            raise PermissionError('Wrong PIN.')
        return True

    def guardar_camaras(self, lista):
        normalizadas = validar_camaras(lista, permitir_inactivas=True)
        if not any(c.get('activa', True) for c in normalizadas):
            raise ValueError('At least one chamber must stay active.')
        conf = leer_json(self.ruta_config, {}) or {}
        conf['camaras'] = normalizadas
        if os.path.exists(self.ruta_config):
            shutil.copy2(self.ruta_config, self.ruta_config + '.respaldo')
        escribir_json(self.ruta_config, conf)


def leer_secreto(ruta):
    if not os.path.isabs(ruta):
        ruta = os.path.join(AQUI, ruta)
    try:
        with open(ruta, encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''


# ------------------------------------------------------------------ página web

class Manejador(BaseHTTPRequestHandler):
    server_version = 'MonitorCamaras/' + VERSION
    sys_version = ''
    monitor = None

    def log_message(self, formato, *args):
        pass

    def _enviar(self, codigo, cuerpo, tipo, extra=None, cache='no-store'):
        self.send_response(codigo)
        self.send_header('Content-Type', tipo)
        self.send_header('Content-Length', str(len(cuerpo)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(cuerpo)

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(limpio(datos), ensure_ascii=False, allow_nan=False).encode('utf-8')
        self._enviar(codigo, cuerpo, 'application/json; charset=utf-8')

    def _error(self, codigo, texto):
        self._json({'error': texto}, codigo)

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._error(500, 'Internal monitor error: %s' % exc)
            except Exception:
                pass

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._error(500, 'Internal monitor error: %s' % exc)
            except Exception:
                pass

    def _no_permitido(self):
        self.send_response(405)
        self.send_header('Allow', 'GET, HEAD, POST')
        self.send_header('Content-Length', '0')
        self.end_headers()

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _no_permitido

    def _get(self):
        url = urlparse(self.path)
        ruta = url.path
        q = parse_qs(url.query)
        m = self.monitor
        if ruta in ARCHIVOS_WEB:
            nombre, tipo = ARCHIVOS_WEB[ruta]
            try:
                with open(os.path.join(WEB, nombre), 'rb') as f:
                    cuerpo = f.read()
            except OSError:
                return self._error(404, 'The file web/%s is missing next to the program.' % nombre)
            return self._enviar(200, cuerpo, tipo)
        if ruta == '/logo':
            # The company logo, if someone put it in web/ (logo.svg, logo.png, logo.jpg or logo.webp)
            for nombre_logo, tipo_logo in LOGOS:
                ruta_logo = os.path.join(WEB, nombre_logo)
                if os.path.isfile(ruta_logo) and os.path.getsize(ruta_logo) <= MAX_FOTO:
                    with open(ruta_logo, 'rb') as f:
                        cuerpo = f.read()
                    return self._enviar(200, cuerpo, tipo_logo, {'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'"},
                                        cache='public, max-age=3600')
            return self._error(404, 'There is no logo in web/ (logo.svg, logo.png, logo.jpg or logo.webp).')
        if ruta == '/api/salud':
            return self._json({'ok': True, 'version': VERSION, 'ahora': time.time()})
        if ruta == '/api/camaras':
            return self._json(m.estado())
        if ruta == '/api/fila':
            return self._json({'ahora': time.time(), 'solicitudes': m.fila.listar(incluir_cerradas=True),
                               'tipos': F.TIPOS, 'estados': F.ESTADOS,
                               'camaras': [{'eqpt': c.eqpt, 'nombre': c.conf.get('nombre', ''),
                                            'capacidad': c.capacidad()} for c in m.camaras],
                               'jira': m.jira is not None})
        if ruta == '/api/planeacion':
            return self._json(m.planeacion())
        if ruta == '/api/ajustes':
            return self._json(estado_ajustes(m))
        partes = ruta.strip('/').split('/')
        if len(partes) == 2 and partes[0] == 'foto':
            # Solo fotos de cámaras que están en camaras.json, y solo de web/fotos
            eqpt = partes[1]
            if not EQPT_VALIDO.match(eqpt) or m.camara(eqpt) is None:
                return self._error(404, 'There is no chamber with that name.')
            ruta_foto, tipo_foto = buscar_foto(eqpt)
            if not ruta_foto:
                return self._error(404, 'This chamber has no photo in web/fotos.')
            if os.path.getsize(ruta_foto) > MAX_FOTO:
                return self._error(413, 'The photo is larger than 15 MB. Make it smaller.')
            with open(ruta_foto, 'rb') as f:
                cuerpo = f.read()
            return self._enviar(200, cuerpo, tipo_foto, cache='public, max-age=86400')
        if len(partes) == 4 and partes[:3] == ['api', 'jira', 'wr']:
            try:
                return self._json(m.wr(partes[3]))
            except J.ErrorJira as exc:
                return self._error(404, str(exc))
        if len(partes) == 3 and partes[0] == 'reporte':
            cam = m.camara(partes[1])
            ruta_reporte = cam.reportes.ruta(partes[2]) if cam is not None else None
            if not ruta_reporte:
                return self._error(404, 'That report does not exist.')
            with open(ruta_reporte, 'rb') as f:
                cuerpo = f.read()
            ext = partes[2].rsplit('.', 1)[-1]
            extra = {'Content-Disposition': '%s; filename="%s"' % ('attachment' if ext == 'csv' else 'inline', partes[2])}
            if ext == 'html':
                extra['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
            return self._enviar(200, cuerpo, {'html': 'text/html; charset=utf-8', 'pdf': 'application/pdf',
                                              'csv': 'text/csv; charset=utf-8'}[ext], extra)
        if len(partes) == 3 and partes[0] == 'api' and partes[1] in ('camara', 'historial', 'archivos', 'uso',
                                                                     'reportes', 'jira-vista'):
            cam = m.camara(partes[2])
            if cam is None:
                return self._error(404, 'There is no chamber %s in camaras.json.' % partes[2])
            if partes[1] == 'camara':
                return self._json(dict(cam.resumen(True), ahora=time.time(), control=m.control.estado_para(cam),
                                       jira_acciones={'modo': m.jira_acciones.modo,
                                                      'recientes': m.jira_acciones.lista(cam.eqpt)}))
            if partes[1] == 'reportes':
                return self._json({'reportes': cam.reportes.listar(50)})
            if partes[1] == 'jira-vista':
                return self._json({'modo': m.jira_acciones.modo,
                                   'acciones': m.jira_acciones.vista_previa(cam, cam.jira_info())})
            if partes[1] == 'historial':
                try:
                    horas = float(q.get('horas', ['6'])[0])
                except ValueError:
                    horas = 6.0
                horas = min(max(horas if math.isfinite(horas) else 6.0, 0.25), HORAS_EN_MEMORIA)
                return self._json({'ahora': time.time(), 'horas': horas, 'puntos': cam.serie(horas)})
            if partes[1] == 'uso':
                try:
                    dias = int(q.get('dias', ['30'])[0])
                except ValueError:
                    dias = 30
                dias = min(max(dias, 1), 120)
                datos = cam.uso(dias)
                return self._json({'dias': datos, 'resumen': U.resumen_uso(datos)})
            return self._json({'archivos': cam.archivos()})
        if len(partes) == 3 and partes[0] == 'descargar':
            cam = m.camara(partes[1])
            nombre = partes[2]
            if cam is not None and ARCHIVO_DESCARGABLE.match(nombre):
                ruta_archivo = os.path.join(cam.carpeta, nombre)
                if os.path.isfile(ruta_archivo):
                    with open(ruta_archivo, 'rb') as f:
                        cuerpo = f.read()
                    return self._enviar(200, cuerpo, 'text/csv; charset=utf-8', {
                        'Content-Disposition': 'attachment; filename="%s_%s"' % (cam.eqpt, nombre)})
            return self._error(404, 'That file does not exist.')
        return self._error(404, 'That page does not exist.')

    # --- escrituras: datos del monitor (fila, ajustes, tolerancias, reportes) y, solo si está prendido,
    #     las órdenes de perfil de control.py
    def _cuerpo(self):
        if self.headers.get('X-Monitor') != '1' or 'application/json' not in (self.headers.get('Content-Type') or ''):
            raise PermissionError('Request not allowed.')
        largo = int(self.headers.get('Content-Length') or 0)
        if largo <= 0 or largo > 65536:
            raise ValueError('Empty or too large request.')
        datos = json.loads(self.rfile.read(largo).decode('utf-8'))
        if not isinstance(datos, dict):
            raise ValueError('Invalid data.')
        return datos

    def _post(self):
        m = self.monitor
        partes = urlparse(self.path).path.strip('/').split('/')
        try:
            datos = self._cuerpo()
            if partes == ['api', 'fila']:
                info = None
                if m.jira is not None:
                    try:
                        info = m.wr(str(datos.get('wr', '')))
                    except J.ErrorJira:
                        info = None
                s = m.fila.agregar(datos, info)
                log('Queue: %s added %s' % (s['creado_por'], s['wr']))
                return self._json({'ok': True, 'solicitud': s})
            if len(partes) == 4 and partes[:2] == ['api', 'fila'] and partes[3] in ('estado', 'mover'):
                if partes[3] == 'estado':
                    s = m.fila.cambiar_estado(partes[2], datos.get('estado'), datos.get('quien'), datos.get('camara', ''))
                else:
                    s = m.fila.mover(partes[2], datos.get('direccion'), datos.get('quien'))
                return self._json({'ok': True, 'solicitud': s})
            if partes == ['api', 'ajustes', 'camaras']:
                m.pin_correcto(datos.get('pin'))
                m.guardar_camaras(datos.get('camaras'))
                log('Settings: camaras.json was saved from the page. The monitor is restarting.')
                m.reiniciar.set()
                return self._json({'ok': True, 'reinicio': True})
            if partes == ['api', 'ajustes', 'probar-aviso']:
                m.pin_correcto(datos.get('pin'))
                if m.avisador is None or not m.avisador.webhook:
                    raise ValueError('Teams is not set up. Run --configurar on the Raspberry Pi.')
                correo = str(datos.get('correo') or '').strip()
                if not F.CORREO.match(correo):
                    raise ValueError('Enter a valid email.')
                m.avisador.probar(correo)
                return self._json({'ok': True})
            if len(partes) == 3 and partes[0] == 'api' and partes[1] in ('reporte', 'desviacion', 'control'):
                cam = m.camara(partes[2])
                if cam is None:
                    return self._error(404, 'There is no chamber %s in camaras.json.' % partes[2])
                quien = str(datos.get('quien') or '').strip()[:60]
                if partes[1] == 'reporte':
                    motivo = ('requested by %s' % quien) if quien else 'requested from the page'
                    if datos.get('ultima'):
                        registro = m.hacer_reporte(cam, motivo)
                    else:
                        registro = m.hacer_reporte(cam, motivo, hasta=hora_de(datos.get('hasta')), desde=hora_de(datos.get('desde')))
                    log('%s  Report %s (%s)' % (cam.eqpt, registro['id'], motivo))
                    return self._json({'ok': True, 'reporte': registro})
                if partes[1] == 'desviacion':
                    if datos.get('quitar'):
                        cam.desviacion.quitar_prueba()
                        cam.agregar_evento('%s removed the tolerance for this test' % (quien or 'Someone'))
                    else:
                        t = cam.desviacion.poner_prueba(datos, quien)
                        cam.agregar_evento('%s set the tolerance for this test: ±%g °C, ±%g %%RH, %d min' % (
                            quien, t['temp'], t['hum'], t['minutos']))
                    return self._json({'ok': True, 'desviacion': cam.desviacion.resumen()})
                registro = m.control.ejecutar(cam, datos, desde=self.client_address[0])
                return self._json({'ok': registro['resultado'] == 'hecha', 'orden': registro})
            return self._error(404, 'That action does not exist.')
        except PermissionError as exc:
            return self._error(403, str(exc))
        except CTL.Rechazo as exc:
            return self._error(400, str(exc))
        except (F.ErrorFila, R.ErrorReporte, ValueError, KeyError, TypeError) as exc:
            return self._error(400, str(exc) or 'Invalid data.')


def estado_ajustes(m):
    conf = leer_json(m.ruta_config, {}) or {}
    av = m.avisador
    jira_errores = [c.jira_error for c in m.camaras if c.jira_error]
    return {
        'version': VERSION,
        'camaras': conf.get('camaras', []),
        'tipos': list(C.TIPOS),
        'pin': bool(m.ajustes.get('pin_hash')),
        'jira': {'configurado': m.jira is not None, 'cuenta': m.jira_cuenta,
                 'error': jira_errores[0] if jira_errores else None},
        'teams': {'configurado': bool(av and av.activo), 'modo': av.modo if av else None,
                  'modo_prueba': bool(av and av.modo_prueba),
                  'encargado': av.encargado if av else None, 'responsable': av.responsable if av else None,
                  'recientes': list(reversed(av.envio.recientes[-15:])) if av else [],
                  'pendientes': av.envio.pendientes_cuantos() if av else 0},
        'respaldo': bool(av and av.respaldo_activo),
        'conservar_meses': m.conservar_meses,
        'control': {'activo': m.control.activo, 'usuarios': [u['nombre'] for u in m.control.usuarios],
                    'camaras': [c.eqpt for c in m.camaras if c.conf.get('control')]},
        'jira_escritura': m.jira_acciones.modo,
        'reportes': {'sharepoint': bool(av and av.respaldo_activo and av.reportes_a_sharepoint),
                     'carpeta': bool(av and av.carpeta_reportes_url)},
    }


# ------------------------------------------------------------------ configuración

def validar_camaras(lista, permitir_inactivas=False):
    if not isinstance(lista, list):
        raise ValueError('The chamber list is not valid.')
    salida, vistas = [], set()
    for c in lista:
        if not isinstance(c, dict):
            raise ValueError('A chamber in the list is not valid.')
        c = dict(c)
        eqpt = str(c.get('eqpt', '')).strip()
        if not EQPT_VALIDO.match(eqpt):
            raise ValueError('Each chamber needs an "eqpt" with letters, numbers or dashes, for example "EQPT-5394". Check: %r' % eqpt)
        if eqpt in vistas:
            raise ValueError('Chamber %s appears twice.' % eqpt)
        vistas.add(eqpt)
        c['eqpt'] = eqpt
        if c.get('tipo') not in C.TIPOS:
            raise ValueError('Chamber %s has "tipo": %r. Use one of these: %s.' % (eqpt, c.get('tipo'), ', '.join(C.TIPOS)))
        ip = str(c.get('ip', '')).strip()
        if not ip or len(ip) > 100 or any(ch.isspace() for ch in ip):
            raise ValueError('Chamber %s is missing a valid "ip".' % eqpt)
        c['ip'] = ip
        if c.get('puerto') in (None, ''):
            c['puerto'] = C.PUERTOS_DE_FABRICA[c['tipo']]
        try:
            c['puerto'] = int(c['puerto'])
            c['unit_id'] = int(c.get('unit_id', 1) if c.get('unit_id') not in (None, '') else 1)
        except (TypeError, ValueError):
            raise ValueError('In chamber %s, "puerto" and "unit_id" must be numbers.' % eqpt)
        if not 1 <= c['puerto'] <= 65535 or not 0 <= c['unit_id'] <= 255:
            raise ValueError('In chamber %s, "puerto" goes from 1 to 65535 and "unit_id" from 0 to 255.' % eqpt)
        if c.get('orden_palabras', 'auto') not in ('auto', 'baja-primero', 'alta-primero'):
            raise ValueError('In chamber %s, "orden_palabras" must be auto, baja-primero or alta-primero.' % eqpt)
        if c.get('tiempo_30059', 'por confirmar') not in ('por confirmar', 'programado', 'transcurrido'):
            raise ValueError('In chamber %s, "tiempo_30059" must be por confirmar, programado or transcurrido.' % eqpt)
        for campo in ('nombre', 'ubicacion'):
            c[campo] = str(c.get(campo, '') or '')[:80]
        c['humedad'] = bool(c.get('humedad', True))
        c['activa'] = bool(c.get('activa', True))
        c['control'] = bool(c.get('control', False)) and c['tipo'] == 'smart12'
        if c.get('desviacion') in (None, '', {}):
            c.pop('desviacion', None)
        elif not isinstance(c['desviacion'], dict):
            raise ValueError('In chamber %s, "desviacion" must look like {"temp": 2, "hum": 5, "minutos": 10}.' % eqpt)
        else:
            try:
                c['desviacion'] = DV.validar(c['desviacion'])
            except DV.ErrorTolerancia as exc:
                raise ValueError('In chamber %s: %s' % (eqpt, exc))
        salida.append(c)
    return salida


def cargar_config(ruta):
    if not os.path.exists(ruta):
        ejemplo = os.path.join(AQUI, 'camaras.ejemplo.json')
        if os.path.abspath(ruta) == os.path.join(AQUI, 'camaras.json') and os.path.exists(ejemplo):
            shutil.copy2(ejemplo, ruta)
            print('No había camaras.json: se copió camaras.ejemplo.json. Revisa la IP y el Unit ID.', flush=True)
        else:
            salir('No encontré %s.\nCopia el camaras.json que viene con el programa a esa carpeta.' % ruta)
    try:
        with open(ruta, encoding='utf-8-sig') as f:
            conf = json.load(f)
    except json.JSONDecodeError as exc:
        salir('%s tiene un error en la línea %d, columna %d (%s).\nRevisa que no falten ni sobren comas o comillas.'
              % (os.path.basename(ruta), exc.lineno, exc.colno, exc.msg))
    if not isinstance(conf, dict) or not isinstance(conf.get('camaras'), list):
        salir('%s debe tener una lista "camaras".' % os.path.basename(ruta))
    try:
        todas = validar_camaras(conf['camaras'], permitir_inactivas=True)
    except ValueError as exc:
        salir(str(exc))
    camaras = [c for c in todas if c.get('activa', True)]
    if not camaras:
        salir('%s no tiene ninguna cámara activa.' % os.path.basename(ruta))
    return conf, camaras


def cargar_integraciones():
    datos = leer_json(RUTA_INTEGRACIONES, {}) or {}
    return datos if isinstance(datos, dict) else {}


# ------------------------------------------------------------------ modos de uso

def imprimir_lectura(l):
    filas = [('Controlador', l['tipo_texto']), ('Identificación', l['identificacion']), ('Estado', l['estado_texto'])]
    if l['temp'] is not None or l['temp_sp'] is not None:
        filas.append(('Temperatura', '%s °C   (setpoint %s)' % (con_dos(l['temp']) or '?', con_dos(l['temp_sp']) or '?')))
    if l['hum'] is not None or l['hum_sp'] is not None:
        filas.append(('Humedad', '%s %%HR  (setpoint %s)' % (con_dos(l['hum']) or '?', con_dos(l['hum_sp']) or '?')))
    filas += [('Perfil', l['perfil']), ('Paso', l['paso']),
              ('Transcurrido del paso', lapso(l['transcurrido_paso_s'])),
              ('Registros 30059-30061', lapso(l['tiempo_30059_s'])),
              ('Le falta al paso', lapso(l['restante_paso_s'])),
              ('Le falta al perfil', lapso(l['restante_total_s'])),
              ('Alarmas', ('ACTIVA: ' if l['alarma'] else '') + ('; '.join(l['alarmas']) or 'Ninguna')),
              ('Reloj del controlador', l['reloj_controlador']),
              ('Perfil seleccionado', l.get('perfil_seleccionado')),
              ('Programas guardados', ', '.join(l.get('programas') or [])),
              ('Orden de palabras', l['orden_palabras'])]
    for etiqueta, valor in filas:
        if valor not in (None, ''):
            print('  %-24s %s' % (etiqueta, valor))
    for nota in l['notas']:
        print('  Nota: %s' % nota)


def una_vez(camaras_conf, espera):
    print('\nLectura única (solo lectura: no se cambia nada en los controladores)')
    codigo = 0
    for c in camaras_conf:
        print('\n%s · %s · %s:%d' % (c['eqpt'], c['tipo'], c['ip'], c['puerto']))
        try:
            imprimir_lectura(C.leer(c, espera))
        except C.ErrorCamara as exc:
            print('  Sin conexión: %s' % exc)
            codigo = 1
    print()
    return codigo


def texto_servicio(ruta_config):
    extra = ''
    if os.path.abspath(ruta_config) != os.path.join(AQUI, 'camaras.json'):
        extra = ' --config "%s"' % os.path.abspath(ruta_config)
    return ('[Unit]\n'
            'Description=Monitor de camaras de temperatura\n'
            'After=network-online.target\n'
            'Wants=network-online.target\n\n'
            '[Service]\n'
            'Type=simple\n'
            'User=%s\n'
            'WorkingDirectory=%s\n'
            'ExecStart=%s -u "%s"%s\n'
            'Restart=always\n'
            'RestartSec=10\n'
            'WatchdogSec=180\n'
            'NotifyAccess=main\n\n'
            '[Install]\n'
            'WantedBy=multi-user.target\n') % (getpass.getuser(), AQUI, sys.executable,
                                               os.path.join(AQUI, 'monitor_camaras.py'), extra)


def direcciones_propias():
    ips = []
    try:
        salida = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=3).stdout
        ips = [ip for ip in salida.split() if '.' in ip and not ip.startswith('127.')]
    except (OSError, subprocess.SubprocessError):
        pass
    return ips


def guardar_secreto(nombre, valor):
    os.makedirs(SECRETOS, exist_ok=True)
    os.chmod(SECRETOS, 0o700)
    ruta = os.path.join(SECRETOS, nombre)
    with open(ruta + '.tmp', 'w', encoding='utf-8') as f:
        f.write(valor.strip() + '\n')
    os.chmod(ruta + '.tmp', 0o600)
    os.replace(ruta + '.tmp', ruta)
    return 'secretos/' + nombre


def preguntar(texto, actual=''):
    respuesta = input('%s%s: ' % (texto, (' [%s]' % actual) if actual else '')).strip()
    return respuesta or actual


def si_no(texto, de_fabrica=True):
    r = input('%s [%s]: ' % (texto, 's' if de_fabrica else 'n')).strip().lower()
    if not r:
        return de_fabrica
    return r.startswith('s') or r.startswith('y')


def poner_pin(integ):
    while True:
        pin = getpass.getpass('PIN nuevo para los ajustes de la página (4 a 8 números): ').strip()
        if not re.fullmatch(r'\d{4,8}', pin):
            print('  Deben ser de 4 a 8 números.')
            continue
        if getpass.getpass('Escríbelo otra vez: ').strip() != pin:
            print('  No coinciden. Otra vez.')
            continue
        sal = os.urandom(16)
        integ.setdefault('ajustes', {})
        integ['ajustes']['pin_sal'] = sal.hex()
        integ['ajustes']['pin_hash'] = hashlib.pbkdf2_hmac('sha256', pin.encode('utf-8'), sal, 200000).hex()
        print('  Listo.')
        return


def configurar():
    import avisos
    print('\nConfiguración del monitor: Jira, Teams, PIN, respaldo, control de perfiles y reportes.')
    print('Enter = dejar lo que está entre corchetes. Lo secreto (token, direcciones, PIN) no se muestra.\n')
    integ = cargar_integraciones()

    integ['url_monitor'] = preguntar('1) Dirección del monitor para los botones de los avisos',
                                     integ.get('url_monitor') or 'http://camaras-pi.local:8080')

    jc = integ.setdefault('jira', {})
    print('\n2) Jira (solo lectura: el monitor solo consulta).')
    if si_no('   ¿Conectar con Jira?', jc.get('activo', True)):
        jc['activo'] = True
        jc['correo'] = preguntar('   Tu correo de Atlassian', jc.get('correo') or CORREO_RESPONSABLE)
        token = getpass.getpass('   Token de Jira (pégalo; no se ve. Enter = dejar el actual): ').strip()
        if token:
            jc['token_archivo'] = guardar_secreto('jira_token.txt', token)
        else:
            token = leer_secreto(jc.get('token_archivo', 'secretos/jira_token.txt'))
        if token:
            print('   Probando Jira...')
            try:
                cliente, cuenta = J.conectar(jc['correo'], token)
                jc['url_base'] = cliente.base
                print('   Listo: Jira te reconoce como %s.' % (cuenta.get('nombre') or jc['correo']))
                try:
                    cliente.eqpt('EQPT-5394')
                    print('   También puedo leer la EQPT-5394.')
                except J.ErrorJira as exc:
                    print('   Ojo: no pude leer la EQPT-5394 (%s).' % exc)
            except J.ErrorJira as exc:
                print('   No funcionó: %s' % exc)
        else:
            print('   Sin token: Jira queda apagado hasta que lo pongas.')
        print('   Jira automático: comentario en el WR al arrancar y al terminar cada prueba, y el EQPT a In Use.')
        print('     s = simulacro: solo anota lo que haría, Jira no cambia (de fábrica)')
        print('     r = real: escribe en Jira; necesita un token con el permiso write:jira-work')
        print('     a = apagado')
        actual = {'simulacro': 's', 'real': 'r', 'apagado': 'a'}.get(jc.get('escritura', 'simulacro'), 's')
        r = preguntar('   ¿Cómo lo dejo? (s, r o a)', actual).strip().lower()[:1]
        jc['escritura'] = {'s': 'simulacro', 'r': 'real', 'a': 'apagado'}.get(r, 'simulacro')
        if jc['escritura'] == 'real':
            otro = getpass.getpass('   Token con permiso de escritura (Enter = usar el mismo de arriba): ').strip()
            if otro:
                jc['token_escritura_archivo'] = guardar_secreto('jira_token_escritura.txt', otro)
            print('   Ojo: desde ahora el monitor comentará en los WR y cambiará el estado del EQPT de verdad.')
    else:
        jc['activo'] = False

    tc = integ.setdefault('teams', {})
    print('\n3) Avisos de Teams.')
    url = getpass.getpass('   Dirección (URL) del flujo de Teams (pégala; no se ve. Enter = dejar la actual): ').strip()
    if url:
        if not url.startswith('https://'):
            print('   Esa dirección no empieza con https://. No se guardó.')
        else:
            tc['webhook_archivo'] = guardar_secreto('teams_webhook.txt', url)
    tc['activo'] = True
    tc['modo'] = tc.get('modo', 'directo')
    tc['encargado'] = preguntar('   Correo del encargado de cámaras', tc.get('encargado') or CORREO_ENCARGADO)
    tc['responsable_monitor'] = preguntar('   Tu correo para el aviso diario', tc.get('responsable_monitor') or CORREO_RESPONSABLE)
    print('   Modo prueba: todos los avisos te llegan solo a ti, con una nota de a quién le llegarían.')
    print('   Úsalo los primeros días. Para quitarlo, corre --configurar otra vez y contesta n.')
    tc['modo_prueba'] = si_no('   ¿Modo prueba?', tc.get('modo_prueba', True))
    webhook = leer_secreto(tc.get('webhook_archivo', 'secretos/teams_webhook.txt'))
    if webhook and si_no('   ¿Mando un mensaje de prueba a %s?' % tc['responsable_monitor']):
        tarjeta = avisos.tarjeta('Prueba del monitor de cámaras', 'Good',
                                 subtitulo='Si ves este mensaje, los avisos de Teams funcionan.')
        cuerpo = {'type': 'message',
                  'attachments': [{'contentType': 'application/vnd.microsoft.card.adaptive', 'content': tarjeta}],
                  'tarjeta': tarjeta, 'texto': 'Prueba del monitor de cámaras', 'tipo': 'prueba', 'eqpt': '',
                  'destinatario': tc['responsable_monitor']}
        try:
            estado = avisos.EnvioTeams._post(webhook, cuerpo)
            print('   Teams recibió el mensaje (HTTP %s). Revisa tu chat con el Flow bot en uno o dos minutos.' % estado)
        except Exception as exc:
            print('   No se pudo mandar: %s' % exc)

    print('\n4) PIN para los ajustes de la página.')
    if not (integ.get('ajustes') or {}).get('pin_hash') or si_no('   Ya hay un PIN. ¿Cambiarlo?', False):
        poner_pin(integ)

    rc = integ.setdefault('respaldo', {})
    print('\n5) Respaldo diario de los CSV en SharePoint (opcional).')
    url = getpass.getpass('   Dirección (URL) del flujo de respaldo (Enter = dejar como está): ').strip()
    if url.startswith('https://'):
        rc['webhook_archivo'] = guardar_secreto('respaldo_webhook.txt', url)
        rc['activo'] = True
    elif url:
        print('   Esa dirección no empieza con https://. No se guardó.')
    rc.setdefault('activo', False)
    rc.setdefault('hora', '00:20')
    integ.setdefault('limpieza', {}).setdefault('conservar_meses', 24)

    cc = integ.setdefault('control', {})
    print('\n6) Control de perfiles desde la página (apagado de fábrica).')
    print('   Deja cargar, arrancar, pausar, reanudar y parar perfiles que ya existen en la cámara.')
    print('   Nunca cambia setpoints, programas ni configuración. También hay que prenderlo en cada')
    print('   cámara (Ajustes > Permitir control desde la app) y dar de alta a quién puede usarlo.')
    cc['activo'] = si_no('   ¿Prender el control de perfiles?', cc.get('activo', False))
    if cc['activo'] and not cc.get('usuarios'):
        print('   Todavía no hay usuarios. Agrega al menos uno:')
        escribir_json(RUTA_INTEGRACIONES, integ, privado=True)
        gestionar_usuarios(integ)

    rp = integ.setdefault('reportes', {})
    print('\n7) Reportes de cada prueba (se hacen solos al terminar).')
    rp['carpeta_url'] = preguntar('   Dirección de la carpeta de SharePoint de los reportes, para un botón en los avisos '
                                  '(Enter = sin botón)', rp.get('carpeta_url') or '')
    if rc.get('activo'):
        rp['sharepoint'] = si_no('   ¿Copiar cada reporte (PDF y CSV) a SharePoint con el flujo de respaldo?',
                                 rp.get('sharepoint', True))

    escribir_json(RUTA_INTEGRACIONES, integ, privado=True)
    print('\nGuardado en integraciones.json.')
    print('Si el monitor corre como servicio, reinícialo:  sudo systemctl restart monitor-camaras\n')
    return 0


def gestionar_usuarios(integ=None):
    """--usuarios: quién puede mandar órdenes a los perfiles desde la página, cada quien con su PIN."""
    import control as CTL_
    propio = integ is None
    integ = integ if integ is not None else cargar_integraciones()
    usuarios = integ.setdefault('control', {}).setdefault('usuarios', [])

    def guardar():
        escribir_json(RUTA_INTEGRACIONES, integ, privado=True)

    def escoger(texto):
        r = input(texto).strip()
        if r.isdigit() and 1 <= int(r) <= len(usuarios):
            return usuarios[int(r) - 1]
        print('   Ese número no está en la lista.')
        return None

    def pedir_pin():
        pin = getpass.getpass('   PIN de 4 a 8 números (no se ve): ').strip()
        if getpass.getpass('   Escríbelo otra vez: ').strip() != pin:
            print('   No coinciden.')
            return None
        return pin

    while True:
        print('\n   Personas que pueden mandar órdenes a los perfiles:')
        if not usuarios:
            print('     (nadie todavía)')
        for i, u in enumerate(usuarios, 1):
            print('     %d. %s%s' % (i, u['nombre'], (' · ' + u['correo']) if u.get('correo') else ''))
        r = input('   [a]gregar, [q]uitar, cambiar [p]IN o [s]alir: ').strip().lower()[:1]
        if r == 'a':
            nombre = input('   Nombre: ').strip()
            correo = input('   Correo, para avisarle por Teams (Enter = sin correo): ').strip()
            pin = pedir_pin()
            if pin is None:
                continue
            try:
                u = CTL_.nuevo_usuario(nombre, correo, pin)
            except ValueError as exc:
                print('   ' + str(exc))
                continue
            base, n = u['id'], 2
            while any(x['id'] == u['id'] for x in usuarios):
                u['id'] = '%s%d' % (base, n)
                n += 1
            usuarios.append(u)
            guardar()
            print('   Listo: %s ya puede mandar órdenes.' % u['nombre'])
        elif r == 'q' and usuarios:
            u = escoger('   Número de la persona que se quita: ')
            if u:
                usuarios.remove(u)
                guardar()
                print('   Se quitó a %s.' % u['nombre'])
        elif r == 'p' and usuarios:
            u = escoger('   Número de la persona: ')
            pin = pedir_pin() if u else None
            if u and pin:
                try:
                    nuevo = CTL_.nuevo_usuario(u['nombre'], u.get('correo'), pin)
                except ValueError as exc:
                    print('   ' + str(exc))
                    continue
                u.update(pin_sal=nuevo['pin_sal'], pin_hash=nuevo['pin_hash'])
                guardar()
                print('   Listo, PIN nuevo para %s.' % u['nombre'])
        elif r in ('s', ''):
            break
    if propio:
        print('\nSi el monitor corre como servicio, reinícialo:  sudo systemctl restart monitor-camaras\n')
    return 0


def probar_avisos(correo):
    integ = cargar_integraciones()
    tc = integ.get('teams') or {}
    webhook = leer_secreto(tc.get('webhook_archivo', 'secretos/teams_webhook.txt'))
    if not webhook:
        salir('No hay dirección del flujo de Teams. Corre primero: python3 monitor_camaras.py --configurar')
    import avisos
    destino = correo or tc.get('responsable_monitor') or CORREO_RESPONSABLE
    tarjeta = avisos.tarjeta('Prueba del monitor de cámaras', 'Good',
                             subtitulo='Si ves este mensaje, los avisos de Teams funcionan.',
                             hechos=[('Enviado', datetime.datetime.now().strftime('%b %d, %Y %H:%M'))])
    cuerpo = {'type': 'message',
              'attachments': [{'contentType': 'application/vnd.microsoft.card.adaptive', 'content': tarjeta}],
              'tarjeta': tarjeta, 'texto': 'Prueba del monitor de cámaras', 'tipo': 'prueba', 'eqpt': '',
              'destinatario': destino}
    try:
        estado = avisos.EnvioTeams._post(webhook, cuerpo)
    except Exception as exc:
        salir('No se pudo mandar: %s' % exc)
    print('Teams recibió el mensaje para %s (HTTP %s). Revisa el chat con el Flow bot.' % (destino, estado))
    return 0


def bajar_programas(camaras_conf, eqpt, carpeta_datos):
    import programas_ftp
    cam = next((c for c in camaras_conf if c['eqpt'] == eqpt), None)
    if cam is None:
        salir('No hay ninguna cámara %s activa en camaras.json.' % eqpt)
    destino = os.path.join(carpeta_datos, eqpt, 'programas')
    print('\nBajando programas de %s (%s) por FTP, solo lectura...' % (eqpt, cam['ip']))
    try:
        remota, bajados = programas_ftp.bajar_programas(cam['ip'], destino)
    except programas_ftp.ErrorFTP as exc:
        salir(str(exc))
    if not bajados:
        print('Entré a %s pero no encontré archivos que se pudieran bajar.' % remota)
        return 1
    print('Bajé %d programa(s) de %s a %s:' % (len(bajados), remota, destino))
    for b in bajados:
        print('  ' + b)
    print()
    return 0


def main():
    ap = argparse.ArgumentParser(description='Monitor de cámaras de temperatura.')
    ap.add_argument('--config', default=os.path.join(AQUI, 'camaras.json'), help='lista de cámaras (camaras.json)')
    ap.add_argument('--puerto', type=int, default=None, help='puerto de la página web (de fábrica 8080)')
    ap.add_argument('--solo-esta-pc', action='store_true', help='la página solo se abre desde esta Raspberry')
    ap.add_argument('--una-vez', action='store_true', help='lee una vez cada cámara, lo muestra y sale')
    ap.add_argument('--servicio', action='store_true', help='muestra el archivo de systemd para que arranque solo')
    ap.add_argument('--configurar', action='store_true', help='configura Jira, Teams, PIN, respaldo, control y reportes')
    ap.add_argument('--usuarios', action='store_true', help='quién puede mandar órdenes a los perfiles desde la página')
    ap.add_argument('--probar-avisos', nargs='?', const='', default=None, metavar='CORREO',
                    help='manda un mensaje de prueba por Teams')
    ap.add_argument('--programas', metavar='EQPT', help='baja por FTP los programas guardados en esa cámara (solo lectura)')
    ap.add_argument('--espera', type=float, default=3.0, help='segundos de espera por respuesta del controlador')
    args = ap.parse_args()

    if args.servicio:
        sys.stdout.write(texto_servicio(args.config))
        return 0
    if args.configurar:
        return configurar()
    if args.usuarios:
        return gestionar_usuarios()
    if args.probar_avisos is not None:
        return probar_avisos(args.probar_avisos)

    conf, camaras_conf = cargar_config(args.config)
    if args.una_vez:
        return una_vez(camaras_conf, args.espera)
    if args.programas:
        carpeta = conf.get('carpeta_datos', 'datos')
        carpeta = carpeta if os.path.isabs(carpeta) else os.path.join(AQUI, carpeta)
        return bajar_programas(camaras_conf, args.programas, carpeta)

    integraciones = cargar_integraciones()
    monitor = Monitor(conf, camaras_conf, integraciones, args.espera, args.config)
    Manejador.monitor = monitor
    puerto_web = args.puerto or int(conf.get('puerto_web', 8080))
    escuchar = '127.0.0.1' if args.solo_esta_pc else conf.get('escuchar', '0.0.0.0')
    try:
        servidor = ThreadingHTTPServer((escuchar, puerto_web), Manejador)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            salir('El puerto %d ya está ocupado. ¿Ya hay otro monitor corriendo (por ejemplo, como servicio)?\n'
                  'Ciérralo o usa otro puerto: python3 monitor_camaras.py --puerto 8081' % puerto_web)
        raise
    servidor.daemon_threads = True

    con_control = [c['eqpt'] for c in camaras_conf if c.get('control')] if monitor.control.activo else []
    print('\nMonitor de cámaras %s · %s' % (VERSION, ('control de perfiles PRENDIDO en: ' + ', '.join(con_control))
                                          if con_control else 'las cámaras solo se leen'))
    for c in camaras_conf:
        print('  %-12s %-10s %s:%d  (Unit ID %d)' % (c['eqpt'], c['tipo'], c['ip'], c['puerto'], c['unit_id']))
    print('Jira automático: %s' % {'simulacro': 'simulacro (solo anota lo que haría)', 'real': 'ESCRIBE en Jira',
                                   'apagado': 'apagado'}.get(monitor.jira_acciones.modo))
    av = monitor.avisador
    falta = 'sin configurar (python3 monitor_camaras.py --configurar)'
    apagado = 'apagado en %s' % os.path.basename(args.config)
    print('Jira:  %s' % ('consulta como %s' % monitor.jira_cuenta if monitor.jira
                         else (falta if monitor.usa_jira else apagado)))
    if av and av.activo and av.modo_prueba:
        print('Teams: MODO PRUEBA · todos los avisos solo a %s' % av.responsable)
    else:
        print('Teams: %s' % (('avisos a %s y al técnico del WR' % av.encargado) if av and av.activo
                             else (falta if monitor.usa_avisos else apagado)))
    print('\nÁbrelo en esta Raspberry:  http://localhost:%d' % puerto_web)
    if escuchar != '127.0.0.1':
        print('Desde otra computadora en la misma red:')
        print('  http://%s.local:%d' % (socket.gethostname(), puerto_web))
        for ip in direcciones_propias():
            print('  http://%s:%d' % (ip, puerto_web))
    print('Datos guardados en: %s' % monitor.carpeta_datos)
    print('Para salir: Ctrl + C\n', flush=True)

    ruta_marca = os.path.join(monitor.carpeta_datos, 'monitor_estado.json')
    interrupcion = leer_marca(ruta_marca)
    if interrupcion:
        log('La vez anterior el monitor no terminó normalmente%s.' % (
            (' (%s)' % interrupcion['motivo']) if interrupcion.get('motivo') else ''))
    escribir_marca(ruta_marca, limpio=False, inicio=time.time(), vivo=time.time(), pid=os.getpid())
    url_salud = 'http://%s:%d/api/salud' % ('127.0.0.1' if escuchar in ('', '0.0.0.0') else escuchar, puerto_web)

    detener = threading.Event()
    for i, cam in enumerate(monitor.camaras):
        threading.Thread(target=ciclo, args=(cam, detener, 0.5 * i), daemon=True, name=cam.eqpt).start()
    threading.Thread(target=monitor.mantenimiento, args=(detener,), daemon=True, name='mantenimiento').start()
    hilo_vigilante = threading.Thread(target=vigilante, args=(monitor, detener, url_salud, ruta_marca, interrupcion),
                                      daemon=True, name='vigilante')
    hilo_vigilante.start()

    def vigilar_reinicio():
        monitor.reiniciar.wait()
        time.sleep(1.0)
        servidor.shutdown()
    threading.Thread(target=vigilar_reinicio, daemon=True, name='reinicio').start()

    def terminar(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminar)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        detener.set()
        servidor.server_close()
        hilo_vigilante.join(timeout=3)
    if monitor.reiniciar.is_set():
        motivo = monitor.motivo_reinicio
        # Reinicio pedido desde Ajustes = normal; reinicio del vigilante = se avisa al volver
        escribir_marca(ruta_marca, limpio=motivo is None, vivo=time.time(), motivo=motivo)
        print('\nReiniciando el monitor%s...' % (' con los ajustes nuevos' if motivo is None else ''), flush=True)
        os.execv(sys.executable, [sys.executable] + sys.argv)
    escribir_marca(ruta_marca, limpio=True, fin=time.time())
    print('\nMonitor detenido.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
