#!/usr/bin/env python3
"""
Control de perfiles desde la app (propuesta C). APAGADO DE FÁBRICA.

Solo funciona si se prende en dos lugares:
  - en la Raspberry: python3 monitor_camaras.py --configurar  (sección 6) y usuarios con --usuarios
  - en la cámara: casilla "Permitir control desde la app" en Ajustes (solo TPS Smart 1.2)

Lo único que sabe hacer: escoger un perfil que ya existe en la cámara, cargarlo, arrancarlo,
pausarlo, reanudarlo y pararlo. Solo escribe estos registros (manual de TPS, secciones 16 y 17):
  40170          escoger el perfil de la lista (1 a 10)
  40001 bit 7    cargar el perfil escogido
  40008 bit 2    arrancar · bit 3 parar · bit 5 pausar · bit 4 reanudar
  40198, 40199   grupo de 10 y archivo dentro del grupo (permitidos para listas largas; hoy no se usan)
Cualquier otro registro, bit o valor se rechaza antes de mandar nada. Las órdenes de bit se mandan
como pulso (1 y luego 0) porque la cámara reacciona al encenderse el bit. Después de cada orden se
vuelve a leer la cámara para confirmar que obedeció; si no obedece, se avisa y no se reintenta solo.
Nunca cambia setpoints, programas, alarmas, límites, configuración, red ni la hora.

Reglas que revisa el programa antes de mandar una orden:
  - control prendido en la Raspberry y en esa cámara; usuario autorizado con su propio PIN
  - el número de EQPT escrito a mano para confirmar
  - para arrancar: la lista de revisión completa (puerta, producto, agua, aviso a quien esté cerca),
    la cámara sin alarma y sin modo manual
  - una orden a la vez por cámara y al menos 5 segundos entre órdenes
Todo queda en datos/control.csv y cada orden avisa por Teams al técnico del WR y al encargado.
"""
import csv
import datetime
import hashlib
import hmac
import os
import re
import socket
import struct
import threading
import time

import controladores as C

LISTA_BLANCA = {
    40170: {'tipo': 'valor', 'min': 1, 'max': 10},
    40198: {'tipo': 'valor', 'min': 0, 'max': 9},
    40199: {'tipo': 'valor', 'min': 1, 'max': 10},
    40001: {'tipo': 'bits', 'bits': {7: 'load the selected profile'}},
    40008: {'tipo': 'bits', 'bits': {2: 'arrancar', 3: 'parar', 5: 'pausar', 4: 'reanudar'}},
}
ORDENES = {
    'cargar': 'load the profile',
    'arrancar': 'start the profile',
    'pausar': 'pause the profile',
    'reanudar': 'resume the profile',
    'parar': 'stop the profile',
}
PASADO = {'cargar': 'loaded', 'arrancar': 'started', 'pausar': 'paused', 'reanudar': 'resumed', 'parar': 'stopped'}
REVISION_ARRANQUE = (
    ('puerta', 'The chamber door is closed'),
    ('producto', 'The product or sample is already in place'),
    ('agua', 'If the test uses humidity, there is water for the humidifier'),
    ('aviso', 'I told whoever is working next to the chamber'),
)
ESPERA_ENTRE_ORDENES = 5
ESPERA_CONFIRMAR = 30
ESPERA_PASO = 10
CAMPOS_REGISTRO = ['fecha_hora', 'eqpt', 'orden', 'perfil', 'usuario', 'desde', 'resultado', 'detalle']
ID_USUARIO = re.compile(r'^[a-z0-9]{1,30}$')


class ErrorControl(Exception):
    """La orden no se mandó o la cámara no obedeció, con un mensaje entendible."""


class Rechazo(ErrorControl):
    """La orden se rechazó antes de mandar nada a la cámara."""


# ------------------------------------------------------------------ Modbus: lista blanca de escrituras

class ModbusOrdenes(C.ModbusLectura):
    """El cliente de lectura más una sola función de escritura (6), limitada a la lista blanca."""

    def _revisar(self, registro, valor):
        regla = LISTA_BLANCA.get(registro)
        if regla is None:
            raise Rechazo('Register %d is not on the allowed list. Nothing was sent.' % registro)
        if regla['tipo'] == 'valor':
            if not isinstance(valor, int) or not regla['min'] <= valor <= regla['max']:
                raise Rechazo('Value %r is not allowed in register %d. Nothing was sent.' % (valor, registro))
        else:
            permitidos = sum(1 << b for b in regla['bits'])
            if not isinstance(valor, int) or valor & ~permitidos or bin(valor).count('1') > 1:
                raise Rechazo('Value %r is not allowed in register %d. Nothing was sent.' % (valor, registro))

    def escribir(self, registro, valor):
        self._revisar(registro, valor)
        direccion = registro - 40001
        self.tid = self.tid % 65535 + 1
        self.sock.sendall(struct.pack('>HHHBBHH', self.tid, 0, 6, self.unidad, 6, direccion, valor))
        for _ in range(4):
            tid, _proto, largo, _unidad = struct.unpack('>HHHB', self._exacto(7))
            if largo < 2 or largo > 260:
                raise ErrorControl('Invalid Modbus response received (length %d).' % largo)
            cuerpo = self._exacto(largo - 1)
            if tid != self.tid:
                continue
            if cuerpo[0] == 0x86:
                codigo = cuerpo[1] if len(cuerpo) > 1 else 0
                raise ErrorControl('The chamber rejected the write to %d (Modbus exception %d: %s).'
                                   % (registro, codigo, C.ExcepcionModbus.TEXTOS.get(codigo, 'no description')))
            if cuerpo[0] != 6 or len(cuerpo) < 5 or struct.unpack('>HH', cuerpo[1:5]) != (direccion, valor):
                raise ErrorControl('The chamber answered something different from what was written to %d.' % registro)
            return
        raise ErrorControl('The write confirmation for %d did not arrive.' % registro)

    def pulso(self, registro, bit):
        """Enciende y apaga un bit de orden: la cámara actúa al encenderse."""
        self.escribir(registro, 1 << bit)
        time.sleep(0.4)
        self.escribir(registro, 0)

    def estado_crudo(self):
        """Lo mínimo para confirmar una orden: estado, alarmas y nombres de perfil cargado y escogido."""
        v = self.leer_entrada(0, 8)                       # 30001 a 30008
        n = self.leer_entrada(63, 31)                     # 30064 a 30094
        return {
            'corriendo': bool(v[7] & 1), 'pausa': bool(v[7] & 2), 'manual': bool(v[0] & 4),
            'alarma': bool(v[3] & 1),
            'cargado': C.texto_byte_bajo_primero(n[0:15]) or '',
            'escogido': C.texto_byte_bajo_primero(n[16:31]) or '',
        }


# ------------------------------------------------------------------ usuarios

def _hash(pin, sal_hex):
    return hashlib.pbkdf2_hmac('sha256', str(pin or '').encode('utf-8'), bytes.fromhex(sal_hex), 200000).hex()


def nuevo_usuario(nombre, correo, pin):
    nombre = str(nombre or '').strip()[:60]
    if not nombre:
        raise ValueError('The name is missing.')
    if not re.fullmatch(r'\d{4,8}', str(pin or '')):
        raise ValueError('The PIN must have 4 to 8 digits.')
    base = re.sub(r'[^a-z0-9]', '', nombre.lower().encode('ascii', 'ignore').decode()) or 'usuario'
    sal = os.urandom(16).hex()
    return {'id': base[:30], 'nombre': nombre, 'correo': str(correo or '').strip()[:120],
            'pin_sal': sal, 'pin_hash': _hash(pin, sal), 'creado': time.time()}


# ------------------------------------------------------------------ control

class Control:
    def __init__(self, integraciones, carpeta_datos, monitor, log):
        cfg = integraciones.get('control') or {}
        self.activo = bool(cfg.get('activo', False))
        self.usuarios = [u for u in (cfg.get('usuarios') or []) if isinstance(u, dict) and u.get('pin_hash')]
        self.monitor = monitor
        self.log = log
        self.ruta = os.path.join(carpeta_datos, 'control.csv')
        self.candados = {}
        self.ultima_orden = {}
        self.ultima_hecha = {}             # eqpt -> (hora, orden, usuario), para no repetir avisos
        self.fallas_pin = {}
        self.recientes = []
        self.lock = threading.Lock()

    # --- qué ve la página
    def motivo_apagado(self, cam):
        if cam.conf.get('tipo') != 'smart12':
            return 'Control from the app is only built for TPS Smart 1.2.'
        if not self.activo:
            return 'Off on the Raspberry Pi. Turn it on with: python3 monitor_camaras.py --configurar (section 6).'
        if not cam.conf.get('control'):
            return 'Off for this chamber. Turn it on in Settings with the "Allow control from the app" box.'
        if not self.usuarios:
            return 'There are no authorized users. Add them with: python3 monitor_camaras.py --usuarios'
        return None

    def estado_para(self, cam):
        motivo = self.motivo_apagado(cam)
        l = cam.ultima or {}
        return {
            'disponible': motivo is None, 'motivo': motivo, 'aplica': cam.conf.get('tipo') == 'smart12',
            'usuarios': [{'id': u['id'], 'nombre': u['nombre']} for u in self.usuarios] if motivo is None else [],
            'posibles': self._posibles(l) if motivo is None else [],
            'programas': l.get('programas') or [], 'escogido': l.get('perfil_seleccionado'),
            'revision': [{'id': k, 'texto': t} for k, t in REVISION_ARRANQUE],
            'recientes': [r for r in reversed(self.recientes) if r['eqpt'] == cam.eqpt][:8],
        }

    @staticmethod
    def _posibles(l):
        estado = l.get('estado')
        if l.get('conexion') != 'ok':
            return []
        if estado == 'corriendo':
            return ['pausar', 'parar']
        if estado == 'pausa':
            return ['reanudar', 'parar']
        if estado == 'manual':
            return []
        return ['cargar', 'arrancar']

    # --- revisar y mandar
    def _usuario(self, ident, pin):
        u = next((x for x in self.usuarios if x['id'] == ident), None)
        if u is None:
            raise Rechazo('Pick your name from the list of authorized users.')
        ahora = time.time()
        fallas = [t for t in self.fallas_pin.get(u['id'], []) if ahora - t < 600]
        self.fallas_pin[u['id']] = fallas
        if len(fallas) >= 5:
            raise Rechazo('Too many attempts with a wrong PIN for %s. Wait a few minutes.' % u['nombre'])
        if not hmac.compare_digest(_hash(pin, u['pin_sal']), u['pin_hash']):
            fallas.append(ahora)
            raise Rechazo('Wrong PIN.')
        return u

    def ejecutar(self, cam, datos, desde=''):
        orden = str(datos.get('orden') or '')
        perfil = str(datos.get('perfil') or '').strip()
        registro = {'eqpt': cam.eqpt, 'orden': orden, 'perfil': perfil, 'usuario': '', 'correo': '',
                    'desde': str(desde)[:60], 'hora': time.time(), 'pasos': []}
        candado = self.candados.setdefault(cam.eqpt, threading.Lock())
        if not candado.acquire(blocking=False):
            raise Rechazo('There is already a command in progress for %s. Wait for it to finish.' % cam.eqpt)
        try:
            try:
                u = self._revisar(cam, orden, perfil, datos)
                registro.update(usuario=u['nombre'], correo=u.get('correo') or '')
            except Rechazo as exc:
                registro.update(resultado='rechazada', detalle=str(exc), usuario=self._nombre(datos.get('usuario')))
                self._anotar(registro)
                raise
            self.ultima_orden[cam.eqpt] = time.time()
            try:
                final = self._mandar(cam, orden, perfil, registro)
                registro.update(resultado='hecha', detalle='The chamber confirmed: %s.' % final)
                self.ultima_hecha[cam.eqpt] = (time.time(), orden, registro['usuario'])
            except (ErrorControl, C.ErrorCamara, OSError) as exc:
                registro.update(resultado='failed', detalle=str(exc) or exc.__class__.__name__)
            self._anotar(registro)
            self._avisar(cam, registro)
            return registro
        finally:
            self.ultima_orden[cam.eqpt] = time.time()
            candado.release()

    def orden_reciente(self, eqpt, orden, segundos=120):
        """Quién mandó esa orden desde la app hace poco (para que el aviso normal no se repita)."""
        hora, o, usuario = self.ultima_hecha.get(eqpt, (0, None, None))
        return usuario if o == orden and time.time() - hora < segundos else None

    def _nombre(self, ident):
        u = next((x for x in self.usuarios if x['id'] == ident), None)
        return u['nombre'] if u else str(ident or '')[:30]

    def _revisar(self, cam, orden, perfil, datos):
        motivo = self.motivo_apagado(cam)
        if motivo:
            raise Rechazo(motivo)
        if orden not in ORDENES:
            raise Rechazo('That command does not exist. There is only: load, start, pause, resume and stop.')
        if time.time() - self.ultima_orden.get(cam.eqpt, 0) < ESPERA_ENTRE_ORDENES:
            raise Rechazo('Wait a few seconds between commands.')
        u = self._usuario(str(datos.get('usuario') or ''), datos.get('pin'))
        if str(datos.get('confirmacion') or '').strip().upper() != cam.eqpt.upper():
            raise Rechazo('To confirm, type the chamber number: %s.' % cam.eqpt)
        l = cam.ultima or {}
        if l.get('conexion') != 'ok' or time.time() - l.get('hora', 0) > max(60, 4 * cam.leer_cada):
            raise Rechazo('There is no recent reading from the chamber. Check the connection before sending commands.')
        if orden not in self._posibles(l):
            como = {'corriendo': 'running a profile', 'pausa': 'paused', 'manual': 'in manual mode',
                    'detenida': 'stopped'}.get(l.get('estado'), (l.get('estado_texto') or 'in that state').lower())
            raise Rechazo('Cannot %s: the chamber is %s.' % (ORDENES[orden], como))
        if orden in ('cargar', 'arrancar'):
            programas = l.get('programas') or []
            if orden == 'arrancar' and not perfil:
                perfil = l.get('perfil_seleccionado') or ''
            if perfil not in programas:
                raise Rechazo('Pick a profile from the list saved in the chamber.')
            if len(perfil) > 20:
                raise Rechazo('That profile name has more than 20 characters; the chamber does not load it over Modbus.')
        if orden == 'arrancar':
            if l.get('alarma'):
                raise Rechazo('The chamber has an active alarm. It has to be checked on the chamber before starting.')
            revision = datos.get('revision') or {}
            faltan = [t for k, t in REVISION_ARRANQUE if revision.get(k) is not True]
            if faltan:
                raise Rechazo('To start, confirm the checklist: %s.' % '; '.join(faltan))
        return u

    def _esperar(self, mb, condicion, segundos, que):
        limite = time.time() + segundos
        ultimo = None
        while time.time() < limite:
            ultimo = mb.estado_crudo()
            if condicion(ultimo):
                return ultimo
            time.sleep(1.0)
        raise ErrorControl('The chamber did not confirm %s within %d s (it ended up: %s). It was not retried; check it.'
                           % (que, segundos, self._describir(ultimo)))

    @staticmethod
    def _describir(e):
        if not e:
            return 'no reading'
        estado = 'paused' if e['pausa'] else 'corriendo' if e['corriendo'] else 'in manual' if e['manual'] else 'detenida'
        return '%s, loaded «%s», selected «%s»' % (estado, e['cargado'] or '—', e['escogido'] or '—')

    def _mandar(self, cam, orden, perfil, registro):
        c = cam.conf
        pasos = registro['pasos']
        with ModbusOrdenes(c['ip'], int(c.get('puerto', 502)), int(c.get('unit_id', 1)), 3.0) as mb:
            antes = mb.estado_crudo()
            pasos.append('Before: %s' % self._describir(antes))
            if orden in ('cargar', 'arrancar'):
                if not perfil:
                    perfil = antes['escogido']
                registro['perfil'] = perfil
                if antes['corriendo'] or antes['pausa']:
                    raise ErrorControl('The chamber already has a profile running. Nothing was sent.')
                if antes['cargado'] != perfil:
                    if antes['escogido'] != perfil:
                        programas = (cam.ultima or {}).get('programas') or []
                        indice = programas.index(perfil) + 1
                        mb.escribir(40170, indice)
                        pasos.append('Select profile %d from the list (40170 = %d)' % (indice, indice))
                        self._esperar(mb, lambda e: e['escogido'] == perfil, ESPERA_PASO, 'that it selected «%s»' % perfil)
                    mb.pulso(40001, 7)
                    pasos.append('Load the selected profile (40001 bit 7)')
                    self._esperar(mb, lambda e: e['cargado'] == perfil, ESPERA_PASO, 'that it loaded «%s»' % perfil)
                if orden == 'cargar':
                    return 'profile «%s» loaded' % perfil
                mb.pulso(40008, 2)
                pasos.append('Start (40008 bit 2)')
                self._esperar(mb, lambda e: e['corriendo'] and not e['pausa'], ESPERA_CONFIRMAR, 'that it started')
                return 'running «%s»' % perfil
            if orden == 'pausar':
                mb.pulso(40008, 5)
                pasos.append('Pause (40008 bit 5)')
                self._esperar(mb, lambda e: e['pausa'], ESPERA_CONFIRMAR, 'the pause')
                return 'paused'
            if orden == 'reanudar':
                mb.pulso(40008, 4)
                pasos.append('Resume (40008 bit 4)')
                self._esperar(mb, lambda e: e['corriendo'] and not e['pausa'], ESPERA_CONFIRMAR, 'that it kept running')
                return 'running again'
            mb.pulso(40008, 3)
            pasos.append('Stop (40008 bit 3)')
            self._esperar(mb, lambda e: not e['corriendo'] and not e['pausa'], ESPERA_CONFIRMAR, 'that it stopped')
            return 'detenida'

    # --- registro y avisos
    def _anotar(self, r):
        r = dict(r)
        texto = '%s %s %s%s: %s' % (r.get('usuario') or 'Someone', 'requested' if r['resultado'] != 'hecha' else 'sent',
                                     ORDENES.get(r['orden'], r['orden']),
                                     (' «%s»' % r['perfil']) if r.get('perfil') else '', r['resultado'])
        with self.lock:
            self.recientes = (self.recientes + [{k: r.get(k) for k in ('eqpt', 'orden', 'perfil', 'usuario', 'hora',
                                                                       'resultado', 'detalle', 'pasos')}])[-60:]
        self.log('%s  Control: %s. %s' % (r['eqpt'], texto, r.get('detalle') or ''))
        nueva = not os.path.exists(self.ruta)
        try:
            with open(self.ruta, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                w = csv.writer(f)
                if nueva:
                    w.writerow(CAMPOS_REGISTRO)
                w.writerow([datetime.datetime.fromtimestamp(r['hora']).strftime('%Y-%m-%d %H:%M:%S'), r['eqpt'],
                            r['orden'], r.get('perfil') or '', r.get('usuario') or '', r.get('desde') or '',
                            r['resultado'], (r.get('detalle') or '') + ((' | ' + ' > '.join(r['pasos'])) if r.get('pasos') else '')])
        except OSError:
            pass
        try:
            cam = self.monitor.camara(r['eqpt'])
            if cam is not None and r['resultado'] != 'rechazada':
                cam.agregar_evento('Command from the app: %s %s%s (%s)' % (
                    r.get('usuario') or 'someone', PASADO.get(r['orden'], r['orden']) if r['resultado'] == 'hecha'
                    else 'could not ' + {'cargar': 'load', 'arrancar': 'start', 'pausar': 'pause', 'reanudar': 'resume', 'parar': 'stop'}.get(r['orden'], r['orden']), (' «%s»' % r['perfil']) if r.get('perfil') else '', r['resultado']))
        except Exception:
            pass

    def _avisar(self, cam, r):
        av = self.monitor.avisador
        if av is not None:
            try:
                av.aviso_control(cam, r)
            except Exception as exc:
                self.log('%s  Could not send the command alert on Teams: %s' % (cam.eqpt, exc))
