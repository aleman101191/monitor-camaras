#!/usr/bin/env python3
"""
Avisos por Teams del monitor de cámaras.

La Raspberry manda cada aviso a un flujo de Teams (Workflows) por una dirección web. El flujo lo
entrega como mensaje directo del Flow bot. Por cada aviso se hace una llamada por destinatario.

Avisos de cada cámara (al técnico del WR abierto en Jira y al encargado):
  fin de perfil (con su reporte), paro por falla, pausa, alarma y su fin, desviación y su fin,
  órdenes mandadas desde la app, sin conexión y reconexión.
Otros:
  siguiente en la fila (a quien pidió la cámara), calibración por vencer y respuesta lenta (encargado),
  plan del lunes (encargado y responsable del monitor), latido diario y reinicios del propio monitor
  (responsable del monitor).

Nada de esto toca las cámaras: solo manda mensajes.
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

import jira_lectura

AVISAR_DE_FABRICA = {
    'inicio': False,
    'fin': True,
    'pausa': True,
    'reanuda': False,
    'alarma': True,
    'alarma_fin': True,
    'sin_conexion_minutos': 10,
    'reconexion': True,
    'fila': True,
    'calibracion': True,
    'respuesta_lenta': True,
    'plan_lunes': '07:30',
    'latido': '07:00',
    'reinicio': True,
    'desviacion': True,
    'control': True,
    'reporte': True,
}
PASADO = {'cargar': 'loaded', 'arrancar': 'started', 'pausar': 'paused', 'reanudar': 'resumed', 'parar': 'stopped'}
INFINITIVO = {'cargar': 'load', 'arrancar': 'start', 'pausar': 'pause', 'reanudar': 'resume', 'parar': 'stop'}
REINTENTOS_SEGUNDOS = (30, 120, 600, 1800, 3600)
LECTURAS_PARA_CONFIRMAR = 2
EN_PERFIL = ('corriendo', 'pausa')


def leer_secreto(ruta):
    try:
        with open(ruta, encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''


def fecha_corta(texto):
    """'2026-10-15' -> '15/10'."""
    try:
        d = datetime.datetime.strptime(texto[:10], '%Y-%m-%d')
        return d.strftime('%b %d')
    except (TypeError, ValueError):
        return texto or ''


def hora_texto(t):
    return datetime.datetime.fromtimestamp(t).strftime('%b %d %H:%M')


def duracion(segundos):
    segundos = int(max(0, segundos))
    h, m = segundos // 3600, segundos % 3600 // 60
    if h >= 24:
        return '%d d %d h' % (h // 24, h % 24)
    return '%d h %02d min' % (h, m) if h else '%d min' % m


def numero(v, unidad):
    return '' if v is None else '%.1f %s' % (v, unidad)


def tarjeta(titulo, color='Default', hechos=None, texto=None, acciones=None, subtitulo=None, extra=None):
    cuerpo = [{'type': 'TextBlock', 'text': titulo, 'weight': 'Bolder', 'size': 'Medium', 'wrap': True, 'color': color}]
    if subtitulo:
        cuerpo.append({'type': 'TextBlock', 'text': subtitulo, 'isSubtle': True, 'wrap': True, 'spacing': 'None'})
    hechos = [(t, v) for t, v in (hechos or []) if v not in (None, '')]
    if hechos:
        cuerpo.append({'type': 'FactSet', 'facts': [{'title': t, 'value': str(v)} for t, v in hechos]})
    for bloque in extra or []:
        cuerpo.append(bloque)
    if texto:
        cuerpo.append({'type': 'TextBlock', 'text': texto, 'wrap': True})
    c = {'type': 'AdaptiveCard', '$schema': 'http://adaptivecards.io/schemas/adaptive-card.json',
         'version': '1.4', 'body': cuerpo}
    acciones = [(t, u) for t, u in (acciones or []) if u]
    if acciones:
        c['actions'] = [{'type': 'Action.OpenUrl', 'title': t, 'url': u} for t, u in acciones[:4]]
    return c


# ------------------------------------------------------------------ envío

class EnvioTeams:
    """Cola de envío con reintentos. Registra cada intento en datos/avisos.csv."""

    def __init__(self, carpeta_datos, log):
        self.ruta_log = os.path.join(carpeta_datos, 'avisos.csv')
        self.log = log
        self.pendientes = []
        self.cond = threading.Condition()
        self.recientes = []
        threading.Thread(target=self._trabajar, daemon=True, name='envio-teams').start()

    def mandar(self, url, cuerpo, tipo, eqpt, destinatario):
        with self.cond:
            self.pendientes.append({'url': url, 'cuerpo': cuerpo, 'tipo': tipo, 'eqpt': eqpt,
                                    'destinatario': destinatario, 'intento': 0, 'cuando': time.time()})
            self.cond.notify()

    def _registrar(self, p, resultado, detalle=''):
        fila = [datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), p['tipo'], p['eqpt'] or '',
                p['destinatario'] or '', resultado, detalle]
        self.recientes.append({'hora': time.time(), 'tipo': p['tipo'], 'eqpt': p['eqpt'],
                               'destinatario': p['destinatario'], 'resultado': resultado, 'detalle': detalle})
        self.recientes = self.recientes[-60:]
        nueva = not os.path.exists(self.ruta_log)
        try:
            with open(self.ruta_log, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                w = csv.writer(f)
                if nueva:
                    w.writerow(['fecha_hora', 'tipo', 'eqpt', 'destinatario', 'resultado', 'detalle'])
                w.writerow(fila)
        except OSError:
            pass

    @staticmethod
    def _post(url, cuerpo):
        datos = json.dumps(cuerpo, ensure_ascii=False).encode('utf-8')
        pedido = urllib.request.Request(url, data=datos, method='POST',
                                        headers={'Content-Type': 'application/json; charset=utf-8',
                                                 'User-Agent': 'MonitorCamaras/2.0'})
        with urllib.request.urlopen(pedido, timeout=20) as r:
            return r.status

    def _trabajar(self):
        while True:
            with self.cond:
                while True:
                    ahora = time.time()
                    listos = [p for p in self.pendientes if p['cuando'] <= ahora]
                    if listos:
                        p = listos[0]
                        self.pendientes.remove(p)
                        break
                    espera = min([p['cuando'] for p in self.pendientes], default=ahora + 60) - ahora
                    self.cond.wait(timeout=max(1.0, min(espera, 60)))
            try:
                estado = self._post(p['url'], p['cuerpo'])
                self._registrar(p, 'enviado', 'HTTP %s' % estado)
                continue
            except urllib.error.HTTPError as exc:
                detalle = 'HTTP %d' % exc.code
                definitivo = exc.code in (400, 401, 403, 404)
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                detalle = str(getattr(exc, 'reason', exc))
                definitivo = False
            if not definitivo and p['intento'] < len(REINTENTOS_SEGUNDOS):
                p['cuando'] = time.time() + REINTENTOS_SEGUNDOS[p['intento']]
                p['intento'] += 1
                self._registrar(p, 'reintento', detalle)
                with self.cond:
                    self.pendientes.append(p)
            else:
                self._registrar(p, 'failed', detalle)
                self.log('Could not send a Teams alert (%s, %s): %s' % (p['tipo'], p['destinatario'], detalle))

    def pendientes_cuantos(self):
        with self.cond:
            return len(self.pendientes)


# ------------------------------------------------------------------ reglas

class Avisador:
    def __init__(self, integraciones, aqui, carpeta_datos, monitor, log, enviar=True, forzar_prueba=False):
        teams = integraciones.get('teams') or {}
        self.monitor = monitor
        self.log = log
        self.url_monitor = (integraciones.get('url_monitor') or 'http://camaras-pi.local:8080').rstrip('/')
        self.webhook = leer_secreto(os.path.join(aqui, teams.get('webhook_archivo', 'secretos/teams_webhook.txt')))
        # enviar=False (camaras.json con "avisos": false): se siguen las pruebas y se hacen reportes, sin mandar nada
        self.activo = enviar and bool(teams.get('activo', True)) and self.webhook.startswith('https://')
        reportes = integraciones.get('reportes') or {}
        self.carpeta_reportes_url = str(reportes.get('carpeta_url') or '').strip()
        self.reportes_a_sharepoint = bool(reportes.get('sharepoint', True))
        self.modo = teams.get('modo', 'directo')
        self.encargado = (teams.get('encargado') or '').strip()
        self.responsable = (teams.get('responsable_monitor') or '').strip()
        # Modo prueba: todos los avisos le llegan solo al responsable del monitor, con la lista de a quién iban
        self.modo_prueba = (bool(teams.get('modo_prueba', False)) or forzar_prueba) and bool(self.responsable)
        if forzar_prueba and not self.responsable:
            self.activo = False            # practicar sin responsable: no se manda nada
        self.avisar = dict(AVISAR_DE_FABRICA)
        self.avisar.update(teams.get('avisar') or {})
        respaldo = integraciones.get('respaldo') or {}
        self.respaldo_url = leer_secreto(os.path.join(aqui, respaldo.get('webhook_archivo', 'secretos/respaldo_webhook.txt')))
        self.respaldo_activo = enviar and bool(respaldo.get('activo')) and self.respaldo_url.startswith('https://')
        self.respaldo_hora = respaldo.get('hora', '00:20')
        self.envio = EnvioTeams(carpeta_datos, log)
        # Status of every chamber to a SharePoint list (through a second Power Automate flow), so people can
        # see the chambers from outside the lab Wi-Fi. Every few minutes, and sooner when something changes.
        estado_sp = integraciones.get('estado_sharepoint') or {}
        self.estado_url = leer_secreto(os.path.join(aqui, estado_sp.get('webhook_archivo', 'secretos/estado_webhook.txt')))
        self.estado_activo = (enviar and bool(estado_sp.get('activo', True)) and self.estado_url.startswith('https://')
                              and (not forzar_prueba or bool(estado_sp.get('practica', False))))
        self.estado_cada = max(60, int(estado_sp.get('cada_minutos', 5)) * 60)
        self._estado_ultimo = 0.0
        self._estado_firma = None
        self._estado_error = None
        self.ruta_estado = os.path.join(carpeta_datos, 'avisos_estado.json')
        self.lock = threading.Lock()
        try:
            with open(self.ruta_estado, encoding='utf-8') as f:
                self.estado = json.load(f)
        except (OSError, ValueError):
            self.estado = {}
        self.estado.setdefault('camaras', {})
        self.estado.setdefault('global', {})
        self._ultimo_guardado = 0

    # --- utilidades
    def _guardar(self, forzar=False):
        if not forzar and time.time() - self._ultimo_guardado < 60:
            return
        self._ultimo_guardado = time.time()
        try:
            tmp = self.ruta_estado + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.estado, f, ensure_ascii=False)
            os.replace(tmp, self.ruta_estado)
        except OSError:
            pass

    def _enviar(self, tipo, eqpt, destinatarios, tarjeta_):
        if not self.activo:
            return
        vistos, lista = set(), []
        for d in destinatarios:
            d = (d or '').strip()
            if d and d.lower() not in vistos:
                vistos.add(d.lower())
                lista.append(d)
        if not lista:
            return
        if self.modo_prueba and tipo != 'prueba':
            tarjeta_ = dict(tarjeta_, body=list(tarjeta_['body']) + [{
                'type': 'TextBlock', 'isSubtle': True, 'wrap': True, 'size': 'Small',
                'text': 'Test mode: with the monitor in normal use, this alert would go to %s.' % ', '.join(lista)}])
            lista = [self.responsable]
        resumen = tarjeta_['body'][0]['text']
        base = {'type': 'message',
                'attachments': [{'contentType': 'application/vnd.microsoft.card.adaptive', 'content': tarjeta_}],
                'tarjeta': tarjeta_, 'texto': resumen, 'tipo': tipo, 'eqpt': eqpt or ''}
        if self.modo == 'un_chat':
            cuerpo = dict(base, destinatarios=lista, destinatario=lista[0])
            self.envio.mandar(self.webhook, cuerpo, tipo, eqpt, ', '.join(lista))
        else:
            for d in lista:
                self.envio.mandar(self.webhook, dict(base, destinatario=d), tipo, eqpt, d)

    def _acciones(self, cam, wrs=None):
        acciones = [('Open the monitor', '%s/#%s' % (self.url_monitor, cam.eqpt))]
        for w in (wrs or [])[:2]:
            acciones.append(('View %s' % w['clave'], w.get('url')))
        return acciones

    def _destinatarios_camara(self, cam):
        info = cam.jira_info()
        return jira_lectura.correos_de_tecnicos(info) + [self.encargado], (info or {}).get('wrs', [])

    def _hechos_wr(self, wrs):
        hechos = []
        for w in wrs[:3]:
            quien = w.get('tecnico') or w.get('contacto') or 'no technician'
            fin = (' · ends approx. %s' % fecha_corta(w.get('est_fin'))) if w.get('est_fin') else ''
            hechos.append((w['clave'], '%s (%s)%s' % (w.get('titulo', '')[:70], quien, fin)))
        return hechos

    def _subtitulo(self, cam):
        partes = [cam.conf.get('nombre'), cam.conf.get('ubicacion')]
        return ' · '.join(p for p in partes if p)

    # --- cada lectura
    def al_leer(self, cam, l):
        with self.lock:
            st = self.estado['camaras'].setdefault(cam.eqpt, {})
            try:
                self._evaluar(cam, l, st)
            finally:
                self._guardar()

    def _evaluar(self, cam, l, st):
        ahora = l['hora']
        if l['conexion'] != 'ok':
            st.setdefault('sin_cx_desde', ahora)
            if st.get('sin_cx_desde') is None:
                st['sin_cx_desde'] = ahora
            minutos = self.avisar.get('sin_conexion_minutos') or 0
            if minutos and not st.get('aviso_sin_cx') and ahora - st['sin_cx_desde'] >= minutos * 60:
                st['aviso_sin_cx'] = True
                destinatarios, wrs = self._destinatarios_camara(cam)
                self._enviar('sin_conexion', cam.eqpt, destinatarios, tarjeta(
                    'No connection to %s for %s' % (cam.eqpt, duracion(ahora - st['sin_cx_desde'])),
                    'Warning', subtitulo=self._subtitulo(cam),
                    hechos=[('Detail', l.get('error'))] + self._hechos_wr(wrs),
                    texto='It could be the cable, the Raspberry Pi or the chamber being off. What was already saved is not lost.',
                    acciones=self._acciones(cam, wrs)))
                self._guardar(True)
            return

        if st.get('sin_cx_desde') is not None:
            if st.get('aviso_sin_cx') and self.avisar.get('reconexion'):
                destinatarios, wrs = self._destinatarios_camara(cam)
                self._enviar('reconexion', cam.eqpt, destinatarios, tarjeta(
                    'Connection to %s is back' % cam.eqpt, 'Good', subtitulo=self._subtitulo(cam),
                    hechos=[('Offline', duracion(ahora - st['sin_cx_desde'])), ('Now', l['estado_texto']),
                            ('Temperature', numero(l.get('temp'), '°C'))],
                    acciones=self._acciones(cam, wrs)))
            st['sin_cx_desde'] = None
            st['aviso_sin_cx'] = False

        # Un cambio de estado o de alarma cuenta cuando se repite en lecturas seguidas
        candidato = [l['estado'], bool(l['alarma'])]
        if st.get('candidato') == candidato:
            st['candidato_n'] = st.get('candidato_n', 0) + 1
        else:
            st['candidato'] = candidato
            st['candidato_n'] = 1
        if st.get('estado') is None:
            st.update(estado=l['estado'], alarma=bool(l['alarma']), alarmas=list(l['alarmas']))
            if l['estado'] in EN_PERFIL:
                st['prueba'] = self._nueva_prueba(l, aproximada=True)
            self._guardar(True)
            return
        if st['candidato_n'] >= LECTURAS_PARA_CONFIRMAR:
            self._transiciones(cam, l, st, ahora)
        if l['estado'] in EN_PERFIL and st.get('prueba'):
            self._actualizar_prueba(st['prueba'], l)

    def _nueva_prueba(self, l, aproximada=False):
        return {'inicio': l['hora'], 'aproximada': aproximada, 'perfil': l.get('perfil'),
                'tmin': l.get('temp'), 'tmax': l.get('temp'), 'hmin': l.get('hum'), 'hmax': l.get('hum'),
                'alarmas': 1 if l.get('alarma') else 0}

    def _actualizar_prueba(self, p, l):
        if l.get('perfil'):
            p['perfil'] = l['perfil']
        for clave_min, clave_max, v in (('tmin', 'tmax', l.get('temp')), ('hmin', 'hmax', l.get('hum'))):
            if v is None:
                continue
            p[clave_min] = v if p.get(clave_min) is None else min(p[clave_min], v)
            p[clave_max] = v if p.get(clave_max) is None else max(p[clave_max], v)

    def _transiciones(self, cam, l, st, ahora):
        previo, nuevo = st['estado'], l['estado']
        cambios = False
        if previo != nuevo:
            cambios = True
            if previo not in EN_PERFIL and nuevo == 'corriendo':
                st['prueba'] = self._nueva_prueba(l)
                self._en_hilo('jira-inicio', self._jira_inicio, cam, dict(l))
                if self.avisar.get('inicio') and not self._por_la_app(cam, 'arrancar'):
                    destinatarios, wrs = self._destinatarios_camara(cam)
                    self._enviar('inicio', cam.eqpt, destinatarios, tarjeta(
                        '%s started the profile «%s»' % (cam.eqpt, l.get('perfil') or 'no name'), 'Accent',
                        subtitulo=self._subtitulo(cam),
                        hechos=[('Temperature', numero(l.get('temp'), '°C')), ('Setpoint', numero(l.get('temp_sp'), '°C'))]
                        + self._hechos_wr(wrs), acciones=self._acciones(cam, wrs)))
            elif previo == 'corriendo' and nuevo == 'pausa' and self.avisar.get('pausa') \
                    and not self._por_la_app(cam, 'pausar'):
                destinatarios, wrs = self._destinatarios_camara(cam)
                self._enviar('pausa', cam.eqpt, destinatarios, tarjeta(
                    '%s was paused' % cam.eqpt, 'Warning', subtitulo=self._subtitulo(cam),
                    hechos=[('Profile', l.get('perfil')), ('Step', l.get('paso')),
                            ('Temperature', numero(l.get('temp'), '°C')), ('Humidity', numero(l.get('hum'), '%RH'))]
                    + self._hechos_wr(wrs),
                    texto='While paused, the profile time does not advance.', acciones=self._acciones(cam, wrs)))
            elif previo == 'pausa' and nuevo == 'corriendo' and self.avisar.get('reanuda') \
                    and not self._por_la_app(cam, 'reanudar'):
                destinatarios, wrs = self._destinatarios_camara(cam)
                self._enviar('reanuda', cam.eqpt, destinatarios, tarjeta(
                    '%s kept running after the pause' % cam.eqpt, 'Good', subtitulo=self._subtitulo(cam),
                    acciones=self._acciones(cam, wrs)))
            elif previo in EN_PERFIL and nuevo not in EN_PERFIL:
                self._fin_de_prueba(cam, l, st, ahora)

        if not st.get('alarma') and l['alarma']:
            cambios = True
            if st.get('prueba'):
                st['prueba']['alarmas'] = st['prueba'].get('alarmas', 0) + 1
            if self.avisar.get('alarma'):
                self._aviso_alarma(cam, l)
        elif st.get('alarma') and not l['alarma']:
            cambios = True
            if self.avisar.get('alarma_fin'):
                destinatarios, wrs = self._destinatarios_camara(cam)
                self._enviar('alarma_fin', cam.eqpt, destinatarios, tarjeta(
                    'The alarm on %s cleared' % cam.eqpt, 'Good', subtitulo=self._subtitulo(cam),
                    hechos=[('Now', l['estado_texto']), ('Temperature', numero(l.get('temp'), '°C')),
                            ('Humidity', numero(l.get('hum'), '%RH'))], acciones=self._acciones(cam, wrs)))
        elif st.get('alarma') and l['alarma'] and set(l['alarmas']) - set(st.get('alarmas') or []):
            cambios = True
            if self.avisar.get('alarma'):
                self._aviso_alarma(cam, l, nuevas=sorted(set(l['alarmas']) - set(st.get('alarmas') or [])))
        st.update(estado=nuevo, alarma=bool(l['alarma']), alarmas=list(l['alarmas']))
        if cambios:
            self._guardar(True)

    def _aviso_alarma(self, cam, l, nuevas=None):
        destinatarios, wrs = self._destinatarios_camara(cam)
        lista = nuevas or l['alarmas'] or ['Alarm active: check the ALARMS screen']
        self._enviar('alarma', cam.eqpt, destinatarios, tarjeta(
            ('%s has a new alarm' if nuevas else '%s has an alarm') % cam.eqpt, 'Attention',
            subtitulo=self._subtitulo(cam),
            hechos=[('Alarm', '; '.join(lista)), ('Status', l['estado_texto']),
                    ('Temperature', '%s (setpoint %s)' % (numero(l.get('temp'), '°C'), numero(l.get('temp_sp'), '°C'))),
                    ('Humidity', ('%s (setpoint %s)' % (numero(l.get('hum'), '%RH'), numero(l.get('hum_sp'), '%RH')))
                     if l.get('hum') is not None else None),
                    ('Profile', l.get('perfil'))] + self._hechos_wr(wrs),
            texto='Check the chamber. The monitor only alerts: it does not change anything on it.',
            acciones=self._acciones(cam, wrs)))

    def _en_hilo(self, nombre, funcion, *args):
        def correr():
            try:
                funcion(*args)
            except Exception as exc:
                self.log('Error in %s: %s' % (nombre, exc))
        threading.Thread(target=correr, daemon=True, name=nombre).start()

    def _por_la_app(self, cam, orden):
        control = getattr(self.monitor, 'control', None)
        return control.orden_reciente(cam.eqpt, orden) if control is not None else None

    def _jira_inicio(self, cam, l):
        acciones = getattr(self.monitor, 'jira_acciones', None)
        if acciones is not None:
            acciones.al_arrancar(cam, l, cam.jira_info())

    def _fin_de_prueba(self, cam, l, st, ahora):
        p = st.get('prueba') or {}
        st['prueba'] = None
        siguiente = None
        if self.monitor.fila is not None and self.avisar.get('fila'):
            siguiente = self.monitor.fila.siguiente_para(cam.eqpt, cam.capacidad())
        falla = l['estado'] == 'falla'
        if siguiente and not falla:
            self._aviso_fila(cam, siguiente)
        # El reporte lee el historial y puede tardar unos segundos: se hace aparte para no frenar las lecturas
        self._en_hilo('cierre-' + cam.eqpt, self._cerrar_prueba, cam, dict(l), dict(p), siguiente, falla, ahora)

    def _cerrar_prueba(self, cam, l, p, siguiente, falla, ahora):
        reporte, error_reporte = None, None
        if self.avisar.get('reporte', True) and hasattr(self.monitor, 'hacer_reporte'):
            try:
                reporte = self.monitor.hacer_reporte(cam, motivo='stopped by a fault' if falla else 'end of test',
                                                     hasta=ahora, termino=True)
            except Exception as exc:
                error_reporte = str(exc)
                self.log('%s  Could not make the test report: %s' % (cam.eqpt, exc))
        info = cam.jira_info()
        destinatarios, wrs = self._destinatarios_camara(cam)
        r = (reporte or {}).get('resumen') or {}
        if reporte:
            segundos = reporte['fin'] - reporte['inicio']
            dur = (duracion(segundos) if segundos >= 60 else 'less than 1 min') + \
                (' or more (it started before the monitor\'s records)' if reporte.get('empezo_antes') else '')
        elif p.get('inicio'):
            segundos = ahora - p['inicio']
            dur = ('more than %s' % duracion(segundos) if segundos >= 60 else 'unknown') + \
                ' (it started before the monitor was running)' if p.get('aproximada') else \
                (duracion(segundos) if segundos >= 60 else 'less than 1 min')
        else:
            dur = None
        tmin = r.get('temp_min', p.get('tmin'))
        tmax = r.get('temp_max', p.get('tmax'))
        hmin = r.get('hum_min', p.get('hmin'))
        hmax = r.get('hum_max', p.get('hmax'))
        fuera = None
        if reporte:
            fuera = '%g min of temperature' % r.get('minutos_fuera_temp', 0)
            if hmin is not None:
                fuera += ' · %g min of humidity' % r.get('minutos_fuera_hum', 0)
        hechos = [
            ('Profile', (reporte or {}).get('perfil') or p.get('perfil')),
            ('Duration', dur),
            ('Now', l['estado_texto']),
            ('Temperature', numero(l.get('temp'), '°C')),
            ('Temp. min / max', '%s / %s' % (numero(tmin, '°C'), numero(tmax, '°C')) if tmin is not None else None),
            ('Humidity min / max', '%s / %s' % (numero(hmin, '%RH'), numero(hmax, '%RH')) if hmin is not None else None),
            ('Out of tolerance', fuera),
            ('Alarms during the test', (r.get('alarmas') if reporte else p.get('alarmas')) or 'none'),
            ('Report', 'could not be made: %s' % error_reporte if error_reporte else None),
        ] + self._hechos_wr(wrs)
        if siguiente:
            hechos.append(('Next in the queue', '%s (%s)' % (siguiente['wr'], siguiente.get('tecnico') or '')))
        quien = self._por_la_app(cam, 'parar')
        if quien:
            hechos.insert(2, ('Stopped by', '%s from the app' % quien))
        texto = 'The chamber is free.' if not falla else 'Check the chamber before using it again.'
        if not wrs:
            texto += ' I did not find an open WR in Jira linked to this chamber.'
        acciones = []
        if reporte:
            base = '%s/reporte/%s/' % (self.url_monitor, cam.eqpt)
            acciones += [('View the report', base + reporte['archivos']['html']), ('PDF', base + reporte['archivos']['pdf'])]
            if self.carpeta_reportes_url:
                acciones.append(('Reports folder', self.carpeta_reportes_url))
        acciones += self._acciones(cam, wrs)
        if self.avisar.get('fin'):
            self._enviar('fin', cam.eqpt, destinatarios, tarjeta(
                ('%s stopped due to a fault' if falla else '%s finished the profile') % cam.eqpt,
                'Attention' if falla else 'Good', subtitulo=self._subtitulo(cam), hechos=hechos, texto=texto,
                acciones=acciones))
        if reporte and self.respaldo_activo and self.reportes_a_sharepoint:
            for ext in ('pdf', 'csv'):
                nombre = reporte['archivos'][ext]
                self._subir(os.path.join(cam.carpeta, 'reportes', nombre), 'Reporte_' + nombre, cam.eqpt)
        acciones_jira = getattr(self.monitor, 'jira_acciones', None)
        if acciones_jira is not None:
            resumen = dict(r, perfil=(reporte or {}).get('perfil') or p.get('perfil'), duracion=dur)
            acciones_jira.al_terminar(cam, l, info, resumen, reporte, falla)

    def _subir(self, ruta, destino, carpeta):
        try:
            with open(ruta, 'rb') as f:
                contenido = base64.b64encode(f.read()).decode('ascii')
        except OSError:
            return
        self.envio.mandar(self.respaldo_url, {'tipo': 'respaldo', 'carpeta': carpeta, 'archivo': destino,
                                              'contenido_base64': contenido}, 'respaldo', carpeta, destino)

    # --- estado de las cámaras a la lista de SharePoint
    def estado_periodico(self):
        """Lo llama el monitor cada 30 s. Manda el estado cada estado_cada segundos, o antes si algo cambió."""
        if not self.estado_activo:
            return
        filas = [self._fila_estado(cam) for cam in self.monitor.camaras]
        firma = tuple((f['eqpt'], f['estado'], f['alarma'], f['conectado']) for f in filas)
        ahora = time.time()
        if ahora - self._estado_ultimo < self.estado_cada and not (firma != self._estado_firma and ahora - self._estado_ultimo >= 60):
            return
        self._estado_ultimo = ahora
        self._estado_firma = firma
        cuerpo = {'tipo': 'estado', 'enviado': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'), 'camaras': filas}
        self._en_hilo('estado-sharepoint', self._mandar_estado, cuerpo)

    def _mandar_estado(self, cuerpo):
        try:
            EnvioTeams._post(self.estado_url, cuerpo)
            if self._estado_error:
                self.log('SharePoint status: sending again (%d chambers).' % len(cuerpo['camaras']))
            self._estado_error = None
        except Exception as exc:
            detalle = 'HTTP %d' % exc.code if isinstance(exc, urllib.error.HTTPError) else str(getattr(exc, 'reason', exc))
            if detalle != self._estado_error:
                self.log('SharePoint status: could not send (%s). It will try again in a few minutes.' % detalle)
            self._estado_error = detalle

    def _fila_estado(self, cam):
        r = cam.resumen(False)
        l = r.get('lectura') or {}
        conectado = l.get('conexion') == 'ok'
        datos = l if conectado else (r.get('ultima_buena') or {})

        def num(v):
            try:
                return None if v is None else round(float(v), 1)
            except (TypeError, ValueError):
                return None

        termina = ''
        if conectado and l.get('estado') == 'corriendo' and l.get('restante_total_s'):
            termina = datetime.datetime.fromtimestamp(time.time() + l['restante_total_s']).strftime('%b %d %H:%M')
        hora = l.get('hora') or time.time()
        con_hum = bool(r.get('humedad', True))
        return {
            'eqpt': cam.eqpt,
            'nombre': r.get('nombre') or '',
            'ubicacion': r.get('ubicacion') or '',
            'estado': l.get('estado_texto') or 'No data',
            'conectado': conectado,
            'temperatura': num(datos.get('temp')),
            'sp_temp': num(datos.get('temp_sp')),
            'humedad': num(datos.get('hum')) if con_hum else None,
            'sp_hum': num(datos.get('hum_sp')) if con_hum else None,
            'perfil': (l.get('perfil') or '') if conectado else '',
            'paso': '' if l.get('paso') is None or not conectado else str(l.get('paso')),
            'termina': termina,
            'alarma': bool(l.get('alarma')) if conectado else False,
            'alarmas': '; '.join(l.get('alarmas') or [])[:250] if conectado else '',
            'actualizado': datetime.datetime.utcfromtimestamp(hora).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'hora_local': datetime.datetime.fromtimestamp(hora).strftime('%b %d %H:%M'),
            'online_texto': 'Yes' if conectado else 'No',
            'alarma_texto': ('Yes' if l.get('alarma') else 'No') if conectado else 'No',
            'enlace': '%s/#%s' % (self.url_monitor, cam.eqpt),
        }

    # --- alarma de desviación del monitor (propuesta B)
    def desviacion(self, cam, ev):
        if not self.avisar.get('desviacion'):
            return
        destinatarios, wrs = self._destinatarios_camara(cam)
        canal = 'temperature' if ev['canal'] == 'temp' else 'humidity'
        unidad = '°C' if ev['canal'] == 'temp' else '%RH'
        dif = '%+.1f %s' % (ev.get('max_dif') or 0, unidad)
        if ev['tipo'] == 'inicio':
            no_llega = ev.get('motivo') == 'did not reach the condition'
            self._enviar('desviacion', cam.eqpt, destinatarios, tarjeta(
                ('%s: %s has not reached the setpoint' if no_llega else '%s: %s is out of tolerance')
                % (cam.eqpt, canal), 'Attention', subtitulo=self._subtitulo(cam),
                hechos=[('Reading', numero(ev.get('valor'), unidad)), ('Setpoint', numero(ev.get('sp'), unidad)),
                        ('Difference', '%s (tolerance ±%g %s)' % (dif, ev['tolerancia'], unidad)),
                        ('Out since', '%s (%s)' % (hora_texto(ev['desde']), duracion(ev['hora'] - ev['desde']))),
                        ('Profile', ev.get('perfil')), ('Step', ev.get('paso'))] + self._hechos_wr(wrs),
                texto='The monitor only alerts: the chamber keeps running its profile. Check the door, the load or the equipment.',
                acciones=self._acciones(cam, wrs)))
        else:
            regreso = ev.get('motivo') in ('back within tolerance', 'reached the condition')
            self._enviar('desviacion_fin', cam.eqpt, destinatarios, tarjeta(
                ('%s: %s %s' % (cam.eqpt, canal, ev['motivo'])) if regreso else
                ('%s: the %s deviation ended (%s)' % (cam.eqpt, canal, ev.get('motivo') or '')),
                'Good', subtitulo=self._subtitulo(cam),
                hechos=[('Lasted', duracion(ev['hora'] - ev['desde'])), ('Maximum difference', dif),
                        ('Reading now', numero(ev.get('valor'), unidad)), ('Profile', ev.get('perfil'))],
                acciones=self._acciones(cam, wrs)))

    # --- órdenes desde la app (propuesta C)
    def aviso_control(self, cam, r):
        if not self.avisar.get('control', True):
            return
        destinatarios, wrs = self._destinatarios_camara(cam)
        if r.get('correo'):
            destinatarios.append(r['correo'])
        hecha = r.get('resultado') == 'hecha'
        quien = r.get('usuario') or 'Someone'
        perfil = (' «%s»' % r['perfil']) if r.get('perfil') else ''
        if hecha:
            titulo = '%s %s the profile%s on %s from the app' % (quien, PASADO.get(r['orden'], r['orden']), perfil, cam.eqpt)
        else:
            titulo = 'Could not %s the profile%s on %s from the app' % (INFINITIVO.get(r['orden'], r['orden']), perfil, cam.eqpt)
        self._enviar('control', cam.eqpt, destinatarios, tarjeta(
            titulo, 'Accent' if hecha else 'Attention', subtitulo=self._subtitulo(cam),
            hechos=[('Who', quien), ('Result', r.get('detalle')), ('When', hora_texto(r.get('hora') or time.time()))]
            + self._hechos_wr(wrs),
            texto=('The chamber\'s screen and stop button always take priority over the app.' if hecha
                   else 'It was not retried automatically. Check the chamber.'),
            acciones=self._acciones(cam, wrs)))

    def _aviso_fila(self, cam, s):
        from fila import TIPOS
        self._enviar('fila', cam.eqpt, [s.get('correo'), self.encargado], tarjeta(
            'A chamber is available for your test', 'Good',
            subtitulo='%s · %s' % (cam.eqpt, self._subtitulo(cam)),
            hechos=[('Chamber', '%s (%s)' % (cam.eqpt, TIPOS.get(cam.capacidad(), ''))),
                    ('Your request', '%s %s' % (s['wr'], s.get('wr_titulo') or '')),
                    ('Requested by', s.get('creado_por')), ('From', fecha_corta(s.get('desde')))],
            texto='Confirm with the lab lead to reserve it. If you no longer need it, mark it in the monitor\'s queue.',
            acciones=[('Open the queue', self.url_monitor + '/#fila'), ('View %s' % s['wr'], s.get('wr_url'))]))
        self.monitor.fila.marcar_avisado(s['id'], cam.eqpt)

    # --- tiempos de respuesta (punto 8)
    def respuesta(self, cam, m):
        if m.get('resultado') != 'lento' or not self.avisar.get('respuesta_lenta'):
            return
        try:
            normal = abs(float(m['sp_hasta']) - float(m['temp_inicio'])) / float(m['referencia_grados_por_minuto'])
        except (TypeError, ValueError, ZeroDivisionError):
            normal = None
        self._enviar('respuesta_lenta', cam.eqpt, [self.encargado], tarjeta(
            '%s took longer than normal to %s' % (cam.eqpt, {'enfriar': 'cool down', 'calentar': 'heat up'}.get(m['direccion'], m['direccion'])), 'Warning',
            subtitulo=self._subtitulo(cam),
            hechos=[('Change', 'from %s to %s °C' % (m['sp_desde'], m['sp_hasta'])),
                    ('Took', '%s min' % m['minutos']),
                    ('Normal', '%.0f min' % normal if normal else None),
                    ('Rate', '%s °C/min (normal %s)' % (m['grados_por_minuto'], m['referencia_grados_por_minuto']))],
            texto='If it happens several times in a row, the refrigeration or heating may need service.',
            acciones=self._acciones(cam)))

    # --- tareas programadas
    def tarea_programada(self):
        with self.lock:
            self._tarea_programada()

    def _tarea_programada(self):
        ahora = datetime.datetime.now()
        hoy = ahora.strftime('%Y-%m-%d')
        hhmm = ahora.strftime('%H:%M')
        g = self.estado['global']
        if self.activo and self.responsable and self.avisar.get('latido') and hhmm >= self.avisar['latido'] \
                and g.get('latido') != hoy:
            g['latido'] = hoy
            self._latido()
            self._guardar(True)
        if self.activo and self.avisar.get('plan_lunes') and ahora.weekday() == 0 \
                and hhmm >= self.avisar['plan_lunes'] and g.get('plan') != hoy:
            g['plan'] = hoy
            self._plan_lunes()
            self._guardar(True)
        if self.activo and self.avisar.get('calibracion') and ahora.hour >= 8 and g.get('calibracion') != hoy:
            g['calibracion'] = hoy
            self._revisar_calibraciones()
            self._guardar(True)
        if self.respaldo_activo and hhmm >= self.respaldo_hora and g.get('respaldo') != hoy:
            g['respaldo'] = hoy
            self._respaldo((ahora - datetime.timedelta(days=1)).strftime('%Y-%m-%d'))
            self._guardar(True)

    def _latido(self):
        lineas = []
        for cam in self.monitor.camaras:
            l = cam.ultima or {}
            lineas.append((cam.eqpt, l.get('estado_texto', 'no readings') + (' · ALARM' if l.get('alarma') else '')))
        stats = [c.stats for c in self.monitor.camaras]
        self._enviar('latido', None, [self.responsable], tarjeta(
            'The chamber monitor is running', 'Good',
            subtitulo='Daily check-in. If it does not arrive one day, check the Raspberry Pi.',
            hechos=lineas + [('Good readings', sum(s['lecturas_ok'] for s in stats)),
                             ('Errors', sum(s['errores'] for s in stats)),
                             ('Pending alerts', self.envio.pendientes_cuantos())],
            acciones=[('Open the monitor', self.url_monitor)]))

    def aviso_reinicio(self, interrupcion, volvio):
        """El vigilante reinició el monitor, o el monitor volvió después de un apagón o una falla."""
        if not self.activo or not self.responsable or not self.avisar.get('reinicio'):
            return
        motivo, vivo = interrupcion.get('motivo'), interrupcion.get('vivo')
        if motivo:
            titulo = 'The chamber monitor restarted itself'
            texto = 'The watchdog restarted it so it would keep reading. If it happens often, check the messages on the ' \
                    'Raspberry Pi with: sudo journalctl -u monitor-camaras'
        else:
            titulo = 'The chamber monitor is back after an interruption'
            texto = 'It could be a power outage, the Raspberry Pi being unplugged or the program getting stuck. The chambers ' \
                    'keep working on their own; only the data for that period is missing.'
        hechos = [('Reason', motivo)]
        if vivo:
            hechos.append(('Last signal', hora_texto(vivo)))
        hechos.append(('Back at', hora_texto(volvio)))
        if vivo and volvio > vivo + 60:
            hechos.append(('No data', ('at most %s' if not motivo else '%s') % duracion(volvio - vivo)))
        for cam in self.monitor.camaras:
            l = cam.ultima or {}
            hechos.append((cam.eqpt, l.get('estado_texto', 'no readings') + (' · ALARM' if l.get('alarma') else '')))
        self._enviar('reinicio', None, [self.responsable], tarjeta(
            titulo, 'Warning', hechos=hechos, texto=texto, acciones=[('Open the monitor', self.url_monitor)]))

    def resumen_plan(self):
        """Lo mismo que muestra la página de planeación, en texto corto."""
        hechos = []
        for cam in self.monitor.camaras:
            l = cam.ultima or {}
            info = cam.jira_info() or {}
            partes = [l.get('estado_texto', 'no readings')]
            if l.get('perfil'):
                partes.append('«%s»' % l['perfil'])
            for w in info.get('wrs', [])[:2]:
                partes.append('%s ends approx. %s (%s)' % (w['clave'], fecha_corta(w.get('est_fin')) or '¿?',
                                                             w.get('tecnico') or 'no technician'))
            uso = cam.resumen_uso(7)
            if uso.get('porcentaje_uso') is not None:
                partes.append('7-day use: %d %%' % uso['porcentaje_uso'])
            hechos.append((cam.eqpt, ' · '.join(partes)))
        solicitudes = self.monitor.fila.listar() if self.monitor.fila else []
        return hechos, solicitudes

    def _plan_lunes(self):
        from fila import TIPOS
        hechos, solicitudes = self.resumen_plan()
        fila_hechos = []
        for i, s in enumerate(solicitudes[:8]):
            partes = [(s.get('wr_titulo') or '')[:50], TIPOS.get(s['tipo'], s['tipo']), 'from ' + fecha_corta(s.get('desde')),
                      s.get('tecnico') or s.get('creado_por') or '']
            if s.get('estado') == 'avisado':
                partes.append('already notified')
            fila_hechos.append(('%d. %s' % (i + 1, s['wr']), ' · '.join(p for p in partes if p)))
        extra = []
        if fila_hechos:
            extra = [{'type': 'TextBlock', 'text': 'Waiting queue (%d)' % len(solicitudes), 'weight': 'Bolder', 'wrap': True},
                     {'type': 'FactSet', 'facts': [{'title': t, 'value': v} for t, v in fila_hechos]}]
        self._enviar('plan_lunes', None, [self.encargado, self.responsable], tarjeta(
            'Chamber plan · week of %s' % datetime.date.today().strftime('%b %d'), 'Accent',
            hechos=hechos, extra=extra,
            texto=None if fila_hechos else 'Nobody is in the waiting queue.',
            acciones=[('Open the plan', self.url_monitor + '/#planeacion'),
                      ('Open the queue', self.url_monitor + '/#fila')]))

    def _revisar_calibraciones(self):
        hoy = datetime.date.today()
        for cam in self.monitor.camaras:
            info = cam.jira_info() or {}
            texto = info.get('proxima_cal')
            if not texto:
                continue
            try:
                fecha = datetime.datetime.strptime(texto[:10], '%Y-%m-%d').date()
            except ValueError:
                continue
            dias = (fecha - hoy).days
            aplican = [u for u in (30, 7, 0) if dias <= u]
            if not aplican:
                continue
            enviados = self.estado['camaras'].setdefault(cam.eqpt, {}).setdefault('calibracion', {})
            ya = enviados.get(texto, [])
            umbral = min(aplican)
            if umbral in ya:
                continue
            enviados[texto] = sorted(set(ya) | set(aplican))
            titulo = ('The calibration of %s expired on %s' % (cam.eqpt, fecha.strftime('%b %d, %Y'))) if dias < 0 else \
                ('The calibration of %s is due on %s (in %d days)' % (cam.eqpt, fecha.strftime('%b %d, %Y'), dias))
            self._enviar('calibracion', cam.eqpt, [self.encargado], tarjeta(
                titulo, 'Attention' if dias <= 7 else 'Warning', subtitulo=self._subtitulo(cam),
                texto='From Jira (Next Cal). It is best to schedule it before booking the chamber for long tests.',
                acciones=[('View %s in Jira' % cam.eqpt, info.get('url'))]))

    def _respaldo(self, dia):
        for cam in self.monitor.camaras:
            for nombre, destino in ((dia + '.csv', '%s_%s.csv' % (cam.eqpt, dia)),
                                    ('eventos.csv', '%s_eventos_%s.csv' % (cam.eqpt, dia))):
                ruta = os.path.join(cam.carpeta, nombre)
                if not os.path.isfile(ruta):
                    continue
                try:
                    with open(ruta, 'rb') as f:
                        contenido = base64.b64encode(f.read()).decode('ascii')
                except OSError:
                    continue
                self.envio.mandar(self.respaldo_url, {'tipo': 'respaldo', 'carpeta': cam.eqpt, 'archivo': destino,
                                                      'contenido_base64': contenido}, 'respaldo', cam.eqpt, destino)

    # --- prueba manual
    def probar(self, destinatario):
        if not self.webhook.startswith('https://'):
            raise ValueError('There is no Teams flow address. Run --configurar first.')
        activo = self.activo
        self.activo = True
        try:
            self._enviar('prueba', None, [destinatario], tarjeta(
                'Chamber monitor test', 'Good',
                subtitulo='If you see this message, the Teams alerts work.',
                hechos=[('Sent', datetime.datetime.now().strftime('%b %d, %Y %H:%M')),
                        ('Chambers', ', '.join(c.eqpt for c in self.monitor.camaras))],
                acciones=[('Open the monitor', self.url_monitor)]))
        finally:
            self.activo = activo
