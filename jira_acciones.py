#!/usr/bin/env python3
"""
Jira automático (punto 4). DE FÁBRICA EN SIMULACRO: anota lo que haría, pero no escribe en Jira.

Cuando una prueba arranca:  un comentario en cada WR abierto ligado al EQPT y, si el EQPT está
                            en "Available", pasarlo a "In Use".
Cuando una prueba termina:  un comentario en cada WR con el resumen y el enlace al reporte.

Modos ("escritura" dentro de "jira" en integraciones.json, se cambia con --configurar):
  simulacro  (de fábrica) se anota en datos/jira_acciones.csv y se muestra en la página; Jira no cambia
  real       además se escribe en Jira; necesita un token con el permiso write:jira-work
  apagado    no hace nada
La lectura de Jira sigue en jira_lectura.py, que solo consulta.
"""
import base64
import csv
import datetime
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request

MODOS = ('simulacro', 'real', 'apagado')
CAMPOS = ['fecha_hora', 'modo', 'eqpt', 'clave', 'accion', 'detalle', 'resultado']


class ErrorEscritura(Exception):
    pass


class JiraEscritura:
    """Las únicas tres llamadas que cambian algo en Jira: comentar, ver transiciones y hacer una transición."""

    def __init__(self, base, correo, token, espera=20):
        self.base = base.rstrip('/')
        self.espera = espera
        credencial = base64.b64encode(('%s:%s' % (correo, token)).encode('utf-8')).decode('ascii')
        self.encabezados = {'Authorization': 'Basic ' + credencial, 'Accept': 'application/json',
                            'Content-Type': 'application/json', 'User-Agent': 'MonitorCamaras/2.1'}

    def _pedir(self, metodo, ruta, cuerpo=None):
        datos = json.dumps(cuerpo).encode('utf-8') if cuerpo is not None else None
        pedido = urllib.request.Request(self.base + ruta, data=datos, headers=self.encabezados, method=metodo)
        try:
            with urllib.request.urlopen(pedido, timeout=self.espera) as r:
                texto = r.read().decode('utf-8') or '{}'
                return json.loads(texto) if texto.strip().startswith(('{', '[')) else {}
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ErrorEscritura('Jira did not allow the write (%d). The token needs the write:jira-work permission.' % exc.code)
            raise ErrorEscritura('Jira answered with error %d.' % exc.code)
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise ErrorEscritura('Could not reach Jira (%s).' % getattr(exc, 'reason', exc))

    def comentar(self, clave, texto):
        self._pedir('POST', '/rest/api/2/issue/%s/comment' % clave, {'body': texto})

    def transicionar(self, clave, destino):
        datos = self._pedir('GET', '/rest/api/2/issue/%s/transitions' % clave)
        for t in datos.get('transitions', []):
            if ((t.get('to') or {}).get('name') or '').lower() == destino.lower():
                self._pedir('POST', '/rest/api/2/issue/%s/transitions' % clave, {'transition': {'id': t['id']}})
                return t.get('name')
        raise ErrorEscritura('%s has no transition that takes it to "%s".' % (clave, destino))


class AccionesJira:
    def __init__(self, integraciones, token, carpeta_datos, log):
        jc = integraciones.get('jira') or {}
        self.modo = jc.get('escritura', 'simulacro')
        if self.modo not in MODOS:
            self.modo = 'simulacro'
        self.url_monitor = (integraciones.get('url_monitor') or 'http://camaras-pi.local:8080').rstrip('/')
        self.cliente = None
        if self.modo == 'real' and token and jc.get('correo'):
            self.cliente = JiraEscritura(jc.get('url_base') or 'https://chamberlaingroup.atlassian.net', jc['correo'], token)
        self.ruta = os.path.join(carpeta_datos, 'jira_acciones.csv')
        self.log = log
        self.recientes = []
        self.lock = threading.Lock()

    def _hacer(self, eqpt, clave, accion, detalle, funcion):
        if self.modo == 'apagado':
            return
        resultado = 'dry run: nothing was written to Jira'
        if self.modo == 'real':
            if self.cliente is None:
                resultado = 'not done: the Jira token is missing'
            else:
                try:
                    extra = funcion()
                    resultado = 'done in Jira' + ((' (%s)' % extra) if extra else '')
                except ErrorEscritura as exc:
                    resultado = 'failed: %s' % exc
        fila = {'hora': time.time(), 'modo': self.modo, 'eqpt': eqpt, 'clave': clave, 'accion': accion,
                'detalle': detalle, 'resultado': resultado}
        with self.lock:
            self.recientes = (self.recientes + [fila])[-60:]
            nueva = not os.path.exists(self.ruta)
            try:
                with open(self.ruta, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                    w = csv.writer(f)
                    if nueva:
                        w.writerow(CAMPOS)
                    w.writerow([datetime.datetime.fromtimestamp(fila['hora']).strftime('%Y-%m-%d %H:%M:%S'), self.modo,
                                eqpt, clave, accion, detalle, resultado])
            except OSError:
                pass
        self.log('%s  Jira (%s): %s %s · %s' % (eqpt, self.modo, accion, clave, resultado))

    # --- qué se haría en cada momento (lo usan las acciones y la vista previa)
    def _plan_arranque(self, eqpt, perfil, hora, info):
        cuando = datetime.datetime.fromtimestamp(hora).strftime('%b %d, %Y %H:%M')
        texto = ('Chamber monitor: %s started the profile "%s" on %s. Automatic comment from the monitor.'
                 % (eqpt, perfil or 'no name', cuando))
        plan = [(w['clave'], 'Comment', texto, lambda w=w: self.cliente.comentar(w['clave'], texto))
                for w in info.get('wrs', [])]
        if (info.get('estado') or '').lower() == 'available':
            plan.append((eqpt, 'Change status', 'From Available to In Use: the chamber started a test',
                         lambda: self.cliente.transicionar(eqpt, 'In Use')))
        return plan

    def _plan_fin(self, eqpt, hora, info, resumen, reporte=None, falla=False):
        r = resumen or {}
        partes = ['Chamber monitor: %s %s the profile "%s" on %s.' % (
            eqpt, 'stopped due to a fault during' if falla else 'finished', r.get('perfil') or 'no name',
            datetime.datetime.fromtimestamp(hora).strftime('%b %d, %Y %H:%M'))]
        if r.get('duracion'):
            partes.append('Duration: %s.' % r['duracion'])
        if r.get('temp_min') is not None:
            partes.append('Temperature: %.1f to %.1f °C.' % (r['temp_min'], r['temp_max']))
        if r.get('hum_min') is not None:
            partes.append('Humidity: %.1f to %.1f %%RH.' % (r['hum_min'], r['hum_max']))
        if r.get('minutos_fuera_temp') is not None:
            partes.append('Out of tolerance: %g min of temperature%s.' % (
                r['minutos_fuera_temp'], (', %g min of humidity' % (r.get('minutos_fuera_hum') or 0))
                if r.get('hum_min') is not None else ''))
        if r.get('alarmas') is not None:
            partes.append('Alarms: %d. Pauses: %d.' % (r.get('alarmas') or 0, r.get('pausas') or 0))
        if reporte:
            partes.append('Report: %s/reporte/%s/%s (opens from the lab Wi-Fi).' % (
                self.url_monitor, eqpt, reporte['archivos']['pdf']))
        partes.append('Automatic comment from the monitor.')
        texto = ' '.join(partes)
        return [(w['clave'], 'Comment', texto, lambda w=w: self.cliente.comentar(w['clave'], texto))
                for w in info.get('wrs', [])]

    def al_arrancar(self, cam, l, info):
        if self.modo == 'apagado' or not info:
            return
        for clave, accion, detalle, funcion in self._plan_arranque(cam.eqpt, l.get('perfil'), l['hora'], info):
            self._hacer(cam.eqpt, clave, accion, detalle, funcion)

    def al_terminar(self, cam, l, info, resumen, reporte=None, falla=False):
        if self.modo == 'apagado' or not info:
            return
        for clave, accion, detalle, funcion in self._plan_fin(cam.eqpt, l['hora'], info, resumen, reporte, falla):
            self._hacer(cam.eqpt, clave, accion, detalle, funcion)

    def vista_previa(self, cam, info):
        """Lo que haría con la prueba de ahora, sin hacerlo ni anotarlo."""
        if not info:
            return []
        l = cam.ultima or {}
        ahora = time.time()
        reporte = (cam.reportes.listar(1) or [None])[0]
        resumen = dict((reporte or {}).get('resumen') or {}, perfil=l.get('perfil') or (reporte or {}).get('perfil'))
        salida = [{'cuando': 'When a test starts', 'clave': c, 'accion': a, 'detalle': d}
                  for c, a, d, _ in self._plan_arranque(cam.eqpt, l.get('perfil'), ahora, info)]
        salida += [{'cuando': 'When the test ends', 'clave': c, 'accion': a, 'detalle': d}
                   for c, a, d, _ in self._plan_fin(cam.eqpt, ahora, info, resumen, reporte)]
        return salida

    def lista(self, eqpt=None, maximo=10):
        with self.lock:
            filas = [f for f in reversed(self.recientes) if eqpt is None or f['eqpt'] == eqpt]
        return filas[:maximo]
