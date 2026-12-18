#!/usr/bin/env python3
"""
Fila de espera de cámaras. Se guarda en datos/fila.json, en la Raspberry.

Cada solicitud lleva el WR de Jira, el tipo de cámara que necesita y desde cuándo. Cuando una cámara
compatible termina su prueba, el monitor avisa por Teams a la primera solicitud de la fila.
Esto solo escribe en el archivo de la fila: nunca toca las cámaras.
"""
import datetime
import json
import os
import re
import threading
import time
import uuid

TIPOS = {
    'temperatura': 'Temperature',
    'temperatura_humedad': 'Temperature and humidity',
}
ESTADOS = {
    'espera': 'Waiting',
    'avisado': 'Notified: a chamber became available',
    'asignado': 'Has a chamber',
    'cancelado': 'Cancelled',
}
CLAVE_WR = re.compile(r'^[A-Z][A-Z0-9]{1,9}-\d{1,7}$')
CORREO = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$')
EQPT = re.compile(r'^[A-Za-z0-9_-]{1,40}$')


class ErrorFila(ValueError):
    """Datos de una solicitud que no se pueden aceptar."""


def capacidad(camara_conf):
    return 'temperatura_humedad' if camara_conf.get('humedad', True) else 'temperatura'


def compatible(tipo_solicitud, capacidad_camara):
    return tipo_solicitud == 'temperatura' or tipo_solicitud == capacidad_camara


def _texto(v, maximo):
    v = '' if v is None else str(v)
    v = ' '.join(v.split())
    if len(v) > maximo:
        raise ErrorFila('A text is too long (maximum %d characters).' % maximo)
    return v


class Fila:
    def __init__(self, ruta):
        self.ruta = ruta
        self.lock = threading.Lock()
        self.solicitudes = []
        self._cargar()

    def _cargar(self):
        try:
            with open(self.ruta, encoding='utf-8') as f:
                datos = json.load(f)
            self.solicitudes = [s for s in datos.get('solicitudes', []) if isinstance(s, dict)]
        except (OSError, ValueError):
            self.solicitudes = []

    def _guardar(self):
        os.makedirs(os.path.dirname(self.ruta), exist_ok=True)
        tmp = self.ruta + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'solicitudes': self.solicitudes}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.ruta)

    def listar(self, incluir_cerradas=False, dias_cerradas=14):
        limite = time.time() - dias_cerradas * 86400
        with self.lock:
            salida = []
            for s in self.solicitudes:
                if s['estado'] in ('asignado', 'cancelado'):
                    if not incluir_cerradas or s.get('cerrado', 0) < limite:
                        continue
                salida.append(dict(s))
            return salida

    def agregar(self, datos, info_wr=None):
        wr = _texto(datos.get('wr'), 20).upper()
        if not CLAVE_WR.match(wr):
            raise ErrorFila('Write the WR as in Jira, for example RM-104844.')
        tipo = datos.get('tipo')
        if tipo not in TIPOS:
            raise ErrorFila('Pick the chamber type.')
        camara = _texto(datos.get('camara'), 40)
        if camara and not EQPT.match(camara):
            raise ErrorFila('The preferred chamber must be an EQPT key, for example EQPT-5394.')
        desde = _texto(datos.get('desde'), 10) or datetime.date.today().strftime('%Y-%m-%d')
        try:
            datetime.datetime.strptime(desde, '%Y-%m-%d')
        except ValueError:
            raise ErrorFila('The "from" date must look like 2026-10-12.')
        quien = _texto(datos.get('quien'), 60)
        if not quien:
            raise ErrorFila('Enter your name so we know who requested it.')
        correo = _texto(datos.get('correo'), 120)
        if correo and not CORREO.match(correo):
            raise ErrorFila('The email does not look valid.')
        notas = _texto(datos.get('notas'), 300)
        info_wr = info_wr or {}
        if not correo:
            correo = info_wr.get('tecnico_correo') or info_wr.get('contacto_correo') or ''
        ahora = time.time()
        solicitud = {
            'id': uuid.uuid4().hex[:10],
            'wr': wr,
            'wr_titulo': info_wr.get('titulo') or _texto(datos.get('wr_titulo'), 160),
            'wr_url': info_wr.get('url'),
            'tecnico': info_wr.get('tecnico') or info_wr.get('contacto') or quien,
            'correo': correo,
            'est_inicio': info_wr.get('est_inicio'),
            'est_fin': info_wr.get('est_fin'),
            'condiciones': info_wr.get('condiciones') or '',
            'tipo': tipo,
            'camara': camara,
            'desde': desde,
            'notas': notas,
            'estado': 'espera',
            'creado': ahora,
            'creado_por': quien,
            'historial': [{'hora': ahora, 'texto': 'Requested by %s' % quien}],
        }
        with self.lock:
            if any(s['wr'] == wr and s['estado'] in ('espera', 'avisado') for s in self.solicitudes):
                raise ErrorFila('%s is already in the queue.' % wr)
            self.solicitudes.append(solicitud)
            self._guardar()
        return dict(solicitud)

    def _buscar(self, ident):
        for s in self.solicitudes:
            if s['id'] == ident:
                return s
        raise ErrorFila('I could not find that request; maybe someone already changed it.')

    def cambiar_estado(self, ident, estado, quien, camara=''):
        if estado not in ESTADOS:
            raise ErrorFila('Unknown status.')
        quien = _texto(quien, 60)
        if not quien:
            raise ErrorFila('Enter your name so we know who made the change.')
        camara = _texto(camara, 40)
        if camara and not EQPT.match(camara):
            raise ErrorFila('Invalid chamber.')
        with self.lock:
            s = self._buscar(ident)
            s['estado'] = estado
            if estado in ('asignado', 'cancelado'):
                s['cerrado'] = time.time()
            if camara:
                s['camara_asignada'] = camara
            texto = '%s: %s' % (quien, ESTADOS[estado]) + (' (%s)' % camara if camara else '')
            s['historial'].append({'hora': time.time(), 'texto': texto})
            self._guardar()
            return dict(s)

    def mover(self, ident, direccion, quien):
        quien = _texto(quien, 60)
        if not quien:
            raise ErrorFila('Enter your name so we know who made the change.')
        with self.lock:
            s = self._buscar(ident)
            abiertas = [x for x in self.solicitudes if x['estado'] in ('espera', 'avisado')]
            if s not in abiertas:
                raise ErrorFila('Only open requests can be moved.')
            i = abiertas.index(s)
            j = i - 1 if direccion == 'arriba' else i + 1
            if j < 0 or j >= len(abiertas):
                return dict(s)
            otro = abiertas[j]
            a, b = self.solicitudes.index(s), self.solicitudes.index(otro)
            self.solicitudes[a], self.solicitudes[b] = otro, s
            s['historial'].append({'hora': time.time(), 'texto': '%s moved it %s' % (quien, {'arriba': 'up', 'abajo': 'down'}.get(direccion, direccion))})
            self._guardar()
            return dict(s)

    def siguiente_para(self, eqpt, cap, hoy=None):
        """Primera solicitud en espera que puede usar esta cámara."""
        hoy = (hoy or datetime.date.today()).strftime('%Y-%m-%d')
        with self.lock:
            for s in self.solicitudes:
                if s['estado'] != 'espera':
                    continue
                if s.get('desde', '') > hoy:
                    continue
                if s.get('camara') and s['camara'] != eqpt:
                    continue
                if compatible(s['tipo'], cap):
                    return dict(s)
        return None

    def marcar_avisado(self, ident, eqpt):
        with self.lock:
            try:
                s = self._buscar(ident)
            except ErrorFila:
                return
            s['estado'] = 'avisado'
            s['avisado_por'] = eqpt
            s['historial'].append({'hora': time.time(), 'texto': 'Notified that %s became available' % eqpt})
            self._guardar()
