#!/usr/bin/env python3
"""
Cómo se lee cada tipo de controlador de cámara. SOLO LECTURA.

Nada en este archivo escribe en un controlador:
  - El cliente Modbus solo tiene las funciones 3 y 4 (leer registros). No existe código para escribir.
  - A los controladores de texto solo se les mandan preguntas que terminan en "?".

Tipos de controlador ("tipo" en camaras.json):
  smart12     TPS Smart 1.2 (Tenney C-EVO)              Modbus TCP, input registers (función 4)
  f4t         Watlow F4T (Tenney TC/TJR, TestEquity)    Modbus TCP, función 3
  thermotron  Thermotron 3800 / 8200 / 8800             comandos de texto por TCP, puerto 8888
  versatenn   Tenney VersaTenn V                        comandos de texto por TCP, puerto 5000

El de Smart 1.2 sigue el mapa de registros del manual de TPS (Smart 1.2, 10-17-2025, secciones 8 a 20).
Los otros tres vienen del lector anterior (lector_camaras.py) y solo se han probado con simuladores.

Cada función leer_*() regresa un diccionario con los mismos campos (ver nueva_lectura()).
"""
import datetime
import math
import re
import socket
import struct
import time

TIPOS = ('smart12', 'f4t', 'thermotron', 'versatenn')
PUERTOS_DE_FABRICA = {'smart12': 502, 'f4t': 502, 'thermotron': 8888, 'versatenn': 5000}


class ErrorCamara(Exception):
    """Error de comunicación con el controlador, con un mensaje entendible."""


def nueva_lectura(tipo_texto):
    return {
        'tipo_texto': tipo_texto,
        'identificacion': None,
        'estado': 'desconocido',     # corriendo, pausa, manual, esperando, terminada, detenida, falla, sin_perfil, desconocido
        'estado_texto': 'No status data',
        'alarma': False,             # True si el controlador marca alarma activa
        'alarmas': [],               # nombres de lo que está encendido
        'temp': None, 'temp_sp': None,   # °C
        'hum': None, 'hum_sp': None,     # %HR
        'perfil': None, 'paso': None, 'tipo_paso': None,
        'transcurrido_paso_s': None,     # segundos que lleva el paso actual
        'tiempo_30059_s': None,          # Smart 1.2: registros 30059 a 30061 (programado o transcurrido)
        'restante_paso_s': None,
        'restante_total_s': None,
        'reloj_controlador': None,
        'orden_palabras': None,
        'perfil_seleccionado': None,     # Smart 1.2: perfil cargado para correr
        'programas': [],                 # Smart 1.2: primeros nombres de la lista de programas guardados
        'notas': [],
        'diagnostico': [],               # lista de {nombre, valor, hex, que_es, lectura}
    }


# ------------------------------------------------------------------ utilidades de red

def abrir(ip, puerto, espera):
    try:
        sock = socket.create_connection((ip, puerto), timeout=espera)
    except socket.timeout:
        raise ErrorCamara('No answer from %s:%d (timed out). Check the cable, the IP '
                          'and that the Raspberry Pi is on the same network as the controller.' % (ip, puerto))
    except ConnectionRefusedError:
        raise ErrorCamara('%s refused the connection on port %d. Check the port in camaras.json.' % (ip, puerto))
    except OSError as exc:
        raise ErrorCamara('Could not connect to %s:%d (%s).' % (ip, puerto, exc.strerror or exc))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(espera)
    return sock


def razonable(v, minimo, maximo):
    return v is not None and math.isfinite(v) and minimo <= v <= maximo and (v == 0 or abs(v) >= 1e-3)


def a_celsius(v, unidad):
    if v is None:
        return None
    return round((v - 32) * 5 / 9, 2) if unidad == 'F' else round(v, 2)


def hms_a_segundos(h, m, s=0):
    if h is None or m is None or s is None:
        return None
    return int(h) * 3600 + int(m) * 60 + int(s)


def bits_encendidos(v):
    return [n for n in range(16) if (v >> n) & 1]


# ------------------------------------------------------------------ Modbus TCP de solo lectura

class ExcepcionModbus(ErrorCamara):
    TEXTOS = {
        1: 'illegal function',
        2: 'illegal data address',
        3: 'illegal data value',
        4: 'device failure',
        6: 'device busy',
        10: 'gateway path unavailable',
        11: 'the target device did not respond; check the Unit ID',
    }

    def __init__(self, codigo, direccion):
        self.codigo = codigo
        super().__init__('The controller answered with Modbus exception %d (%s) when reading address %d.'
                         % (codigo, self.TEXTOS.get(codigo, 'no description'), direccion))


class ModbusLectura:
    """Cliente Modbus TCP mínimo. Solo lee: funciones 3 (holding) y 4 (input registers)."""

    FUNCIONES_PERMITIDAS = (3, 4)

    def __init__(self, ip, puerto, unidad, espera):
        self.ip, self.puerto, self.unidad, self.espera = ip, puerto, unidad, espera
        self.sock = None
        self.tid = 0

    def __enter__(self):
        self.sock = abrir(self.ip, self.puerto, self.espera)
        return self

    def __exit__(self, *_):
        try:
            self.sock.close()
        except OSError:
            pass

    def _exacto(self, n):
        datos = b''
        while len(datos) < n:
            try:
                trozo = self.sock.recv(n - len(datos))
            except socket.timeout:
                raise ErrorCamara('The controller accepted the connection but did not answer in time. '
                                  'Check the Unit ID in camaras.json.')
            if not trozo:
                raise ErrorCamara('The controller closed the connection before answering completely.')
            datos += trozo
        return datos

    def _leer(self, funcion, direccion, cantidad):
        if funcion not in self.FUNCIONES_PERMITIDAS:
            raise ValueError('This client only reads registers.')
        if not 1 <= cantidad <= 125:
            raise ValueError('Only 1 to 125 registers can be read at a time.')
        self.tid = self.tid % 65535 + 1
        self.sock.sendall(struct.pack('>HHHBBHH', self.tid, 0, 6, self.unidad, funcion, direccion, cantidad))
        for _ in range(4):
            tid, _proto, largo, _unidad = struct.unpack('>HHHB', self._exacto(7))
            if largo < 2 or largo > 260:
                raise ErrorCamara('Invalid Modbus response received (length %d).' % largo)
            cuerpo = self._exacto(largo - 1)
            if tid != self.tid:
                continue                      # respuesta vieja o de otro pedido: se ignora
            if cuerpo[0] == (funcion | 0x80):
                raise ExcepcionModbus(cuerpo[1] if len(cuerpo) > 1 else 0, direccion)
            if cuerpo[0] != funcion:
                raise ErrorCamara('Modbus response from a different function received (%d).' % cuerpo[0])
            n = cuerpo[1]
            if n != 2 * cantidad or len(cuerpo) < 2 + n:
                raise ErrorCamara('Incomplete Modbus response: %d bytes arrived and %d were expected.' % (n, 2 * cantidad))
            return list(struct.unpack('>%dH' % cantidad, cuerpo[2:2 + n]))
        raise ErrorCamara('The expected Modbus response did not arrive.')

    def leer_entrada(self, direccion, cantidad):
        """Función 4: input registers. Dirección base 0 (el registro 30001 es la dirección 0)."""
        return self._leer(4, direccion, cantidad)

    def leer_retencion(self, direccion, cantidad):
        """Función 3: holding registers (la usa el Watlow F4T)."""
        return self._leer(3, direccion, cantidad)


def flotante(baja, alta):
    """Dos registros de 16 bits a un número de 32 bits (IEEE 754): primero la palabra baja."""
    return struct.unpack('<f', struct.pack('<HH', baja, alta))[0]


def texto_byte_bajo_primero(valores):
    """Texto guardado dos letras por registro, primero el byte bajo (así lo manda el Smart 1.2)."""
    letras = []
    for v in valores:
        if v is None:
            break
        for c in (v & 0xFF, (v >> 8) & 0xFF):
            if c == 0:
                return ''.join(letras).strip()
            letras.append(chr(c) if 32 <= c < 127 else '·')
    return ''.join(letras).strip()


# ------------------------------------------------------------------ TPS Smart 1.2

SMART12_ETIQUETAS = {
    30001: 'Manual mode status (bit 2 = on)',
    30002: 'Events and light',
    30003: 'No description in the manual',
    30004: 'Alarms (bit 0 = general alarm)',
    30005: 'Deviation alarms',
    30006: 'Refrigeration and TempGuard alarms',
    30007: 'Refrigerant pressure: critical or warning',
    30008: 'Profile (bit 0 = running, bit 1 = paused)',
    30011: 'Temperature setpoint (1st word)', 30012: 'Temperature setpoint (2nd word)',
    30013: 'Temperature (1st word)', 30014: 'Temperature (2nd word)',
    30015: 'Temperature control output (1st)', 30016: 'Temperature control output (2nd)',
    30017: 'Humidity setpoint (1st word)', 30018: 'Humidity setpoint (2nd word)',
    30019: 'Humidity (1st word)', 30020: 'Humidity (2nd word)',
    30021: 'Humidity control output (1st)', 30022: 'Humidity control output (2nd)',
    30023: 'Channel 3: setpoint (1st)', 30025: 'Channel 3: value (1st)', 30027: 'Channel 3: output (1st)',
    30029: 'Channel 4: setpoint (1st)', 30031: 'Channel 4: value (1st)', 30033: 'Channel 4: output (1st)',
    30035: 'Preheater: setpoint (1st)', 30037: 'Preheater: temperature (1st)',
    30039: 'Preheater: output (1st)',
    30043: 'Ramp: channel 1 target (1st)', 30045: 'Ramp: channel 2 target (1st)',
    30047: 'Ramp: channel 3 target (1st)', 30049: 'Ramp: channel 4 target (1st)',
    30053: 'Current step', 30054: 'Step type', 30055: 'Start step',
    30056: 'Step: elapsed hours', 30057: 'Step: elapsed minutes', 30058: 'Step: elapsed seconds',
    30059: 'Programmed or elapsed time: hours', 30060: 'Time: minutes', 30061: 'Time: seconds',
    30062: 'Jump counter',
    30064: 'Profile name (characters 1 and 2)',
    30171: 'Clock: month', 30172: 'Clock: day', 30173: 'Clock: year',
    30174: 'Clock: hour', 30175: 'Clock: minute', 30176: 'Clock: second',
}
for _n in range(30065, 30079):
    SMART12_ETIQUETAS[_n] = 'Profile name (characters %d and %d)' % ((_n - 30064) * 2 + 1, (_n - 30064) * 2 + 2)
for _n in range(30080, 30095):
    SMART12_ETIQUETAS[_n] = 'Selected profile (characters %d and %d)' % ((_n - 30080) * 2 + 1, (_n - 30080) * 2 + 2)
for _i in range(5):                       # el manual documenta 5 nombres de 15 registros (30095 a 30169)
    for _j in range(15):
        SMART12_ETIQUETAS[30095 + _i * 15 + _j] = 'Program list: name %d (characters %d and %d)' % (_i + 1, _j * 2 + 1, _j * 2 + 2)
SMART12_ETIQUETAS[30170] = 'Selected list number'

SMART12_FLOTANTES = (30011, 30013, 30015, 30017, 30019, 30021, 30023, 30025, 30027, 30029, 30031, 30033,
                     30035, 30037, 30039, 30043, 30045, 30047, 30049)

BITS_30004 = {
    2: 'High temperature alarm',
    3: 'Low temperature alarm',
    4: 'High humidity alarm',
    5: 'Low humidity alarm',
    6: 'Channel 3 high alarm',
    7: 'Channel 3 low alarm',
    8: 'Channel 4 high alarm',
    9: 'Channel 4 low alarm',
}
BITS_30005 = {
    0: 'High temperature deviation',
    1: 'Low temperature deviation',
    2: 'High humidity deviation',
    3: 'Low humidity deviation',
    4: 'Channel 3 high deviation',
    5: 'Channel 3 low deviation',
    6: 'Channel 4 high deviation',
    7: 'Channel 4 low deviation',
}
BITS_30006 = {
    0: 'TempGuard (temperature protection)',
    1: 'High stage: high-pressure switch',
    2: 'Low stage: high-pressure switch',
    3: 'High stage: low-pressure switch',
    4: 'Low stage: low-pressure switch',
    5: 'High stage: compressor protection module',
    6: 'Low stage: compressor protection module',
    7: 'High stage: compressor contactor fault',
    8: 'Low stage: compressor contactor fault',
    9: 'Conditioner fan: contactor fault',
    10: 'Condenser fan: contactor fault',
    11: 'Main heater: contactor fault',
}


def leer_smart12(cam, espera=3.0):
    ip = cam['ip']
    puerto = int(cam.get('puerto', 502))
    unidad = int(cam.get('unit_id', 1))
    reg = {}
    with ModbusLectura(ip, puerto, unidad, espera) as mb:
        try:
            for i, v in enumerate(mb.leer_entrada(0, 78)):          # 30001 a 30078
                reg[30001 + i] = v
        except ExcepcionModbus as exc:
            if exc.codigo != 2:
                raise
            # Si no acepta el bloque completo, se piden solo los grupos que se usan
            for inicio, cantidad in ((0, 8), (10, 12), (52, 10), (63, 15)):
                try:
                    for i, v in enumerate(mb.leer_entrada(inicio, cantidad)):
                        reg[30001 + inicio + i] = v
                except ExcepcionModbus:
                    pass
            if not reg:
                raise
        try:
            for i, v in enumerate(mb.leer_entrada(79, 97)):         # 30080 a 30176: perfiles, lista y reloj
                reg[30080 + i] = v
        except ExcepcionModbus:
            try:
                for i, v in enumerate(mb.leer_entrada(170, 6)):     # si no acepta el bloque, solo el reloj
                    reg[30171 + i] = v
            except ExcepcionModbus:
                pass
    return interpretar_smart12(reg, cam)


def interpretar_smart12(reg, cam):
    out = nueva_lectura('TPS Smart 1.2 (Modbus TCP)')
    g = reg.get

    def par(n, orden):
        if n not in reg or n + 1 not in reg:
            return None
        a, b = reg[n], reg[n + 1]
        return flotante(a, b) if orden == 'baja-primero' else flotante(b, a)

    pedido = cam.get('orden_palabras', 'auto')
    orden = pedido if pedido in ('baja-primero', 'alta-primero') else 'baja-primero'
    if pedido not in ('baja-primero', 'alta-primero') and 30013 in reg:
        if not razonable(par(30013, 'baja-primero'), -150, 400) and razonable(par(30013, 'alta-primero'), -150, 400):
            orden = 'alta-primero'
            out['notas'].append('The values arrived high word first; adjusted automatically.')
    out['orden_palabras'] = orden

    def numero(n, minimo, maximo):
        v = par(n, orden)
        if v is None:
            return None
        if not razonable(v, minimo, maximo):
            out['notas'].append('Register %d gave an out-of-range value (%g). Check "orden_palabras" in camaras.json.' % (n, v))
            return None
        return round(v, 2)

    out['temp'] = numero(30013, -150, 400)
    out['temp_sp'] = numero(30011, -150, 400)
    if cam.get('humedad', True):
        out['hum'] = numero(30019, -5, 110)
        out['hum_sp'] = numero(30017, -5, 110)

    v1, v8 = g(30001), g(30008)
    corriendo = v8 is not None and bool(v8 & 1)
    pausa = v8 is not None and bool(v8 & 2)
    manual = v1 is not None and bool(v1 & 4)
    if pausa:
        out['estado'], out['estado_texto'] = 'pausa', 'Profile paused'
    elif corriendo:
        out['estado'], out['estado_texto'] = 'corriendo', 'Running profile'
    elif manual:
        out['estado'], out['estado_texto'] = 'manual', 'Manual mode (fixed setpoint)'
    elif v1 is not None or v8 is not None:
        out['estado'], out['estado_texto'] = 'detenida', 'Stopped'

    v4 = g(30004)
    if v4 is not None:
        general = bool(v4 & 1)
        nombres = [BITS_30004[n] for n in range(3, 10) if (v4 >> n) & 1]
        if (v4 >> 2) & 1:
            if general:
                nombres.insert(0, BITS_30004[2])
            else:
                out['notas'].append('Bit 2 of 30004 is on without a general alarm. The manual also calls it '
                                    '"humidity enabled", so that is most likely what it is.')
        for r, tabla in ((30005, BITS_30005), (30006, BITS_30006)):
            v = g(r)
            if v:
                nombres += [tabla.get(n, 'Unnamed alert: bit %d of %d' % (n, r)) for n in bits_encendidos(v)]
        v7 = g(30007)
        if v7:
            nombres += ['Refrigerant pressure, critical or warning (bit %d of 30007)' % n if n <= 7
                        else 'Unnamed alert: bit %d of 30007' % n for n in bits_encendidos(v7)]
        out['alarma'] = general
        if general and not nombres:
            nombres = ['Alarm active: check the ALARMS screen']
        if nombres and not general:
            out['notas'].append('There are alerts on even though the general alarm is off.')
        out['alarmas'] = nombres

    if corriendo or pausa:
        out['perfil'] = texto_byte_bajo_primero([g(n) for n in range(30064, 30079)]) or None
        out['paso'] = g(30053)
        out['tipo_paso'] = g(30054)
        t1 = hms_a_segundos(g(30056), g(30057), g(30058))
        t2 = hms_a_segundos(g(30059), g(30060), g(30061))
        out['transcurrido_paso_s'] = t1
        out['tiempo_30059_s'] = t2
        modo = cam.get('tiempo_30059', 'por confirmar')
        if modo == 'programado' and t1 is not None and t2 is not None and t2 >= t1:
            out['restante_paso_s'] = t2 - t1

    if all(n in reg for n in range(30171, 30177)):
        out['reloj_controlador'] = '%04d-%02d-%02d %02d:%02d:%02d' % (
            g(30173), g(30171), g(30172), g(30174), g(30175), g(30176))

    if all(n in reg for n in range(30080, 30095)):
        out['perfil_seleccionado'] = texto_byte_bajo_primero([g(n) for n in range(30080, 30095)]) or None
    if all(n in reg for n in range(30095, 30170)):
        nombres = []
        for i in range(5):
            nombre = texto_byte_bajo_primero([g(30095 + i * 15 + j) for j in range(15)])
            if nombre:
                nombres.append(nombre)
        out['programas'] = nombres

    diag = []
    for n in sorted(reg):
        v = reg[n]
        lectura = ''
        if n in SMART12_FLOTANTES:
            f = par(n, orden)
            if f is not None:
                if not math.isfinite(f):
                    lectura = str(f)
                elif f != 0 and (abs(f) >= 1e6 or abs(f) < 1e-3):
                    lectura = '%g (out of range)' % f
                else:
                    lectura = '%.3f' % f
        elif 30001 <= n <= 30008:
            b = bits_encendidos(v)
            lectura = ('bits ' + ', '.join(str(x) for x in b)) if b else 'no bits'
        elif 30064 <= n <= 30078 or 30080 <= n <= 30169:
            lectura = '"%s"' % ''.join(chr(c) if 32 <= c < 127 else '·' for c in (v & 0xFF, (v >> 8) & 0xFF) if c)
        diag.append({'nombre': str(n), 'valor': str(v), 'hex': '0x%04X' % v,
                     'que_es': SMART12_ETIQUETAS.get(n, ''), 'lectura': lectura})
    out['diagnostico'] = diag
    return out


# ------------------------------------------------------------------ Watlow F4T (Modbus TCP, función 3)

def leer_f4t(cam, espera=3.0):
    out = nueva_lectura('Watlow F4T (Modbus TCP)')
    ip = cam['ip']
    puerto = int(cam.get('puerto', 502))
    unidad = int(cam.get('unit_id', 1))
    diag = []

    with ModbusLectura(ip, puerto, unidad, espera) as mb:
        def h(direccion, cantidad, que_es):
            try:
                r = mb.leer_retencion(direccion, cantidad)
            except ExcepcionModbus as exc:
                diag.append({'nombre': str(direccion), 'valor': 'error', 'hex': '', 'que_es': que_es, 'lectura': str(exc)})
                return None
            diag.append({'nombre': str(direccion), 'valor': ' '.join(str(x) for x in r), 'hex': '',
                         'que_es': que_es, 'lectura': ''})
            return r

        pn = h(16, 15, 'Part number')
        if pn:
            out['identificacion'] = 'Watlow F4T ' + ''.join(chr(v) for v in pn if 32 <= v < 127).strip()
        u = h(6730, 1, 'Modbus units (15 = °C, 30 = °F)')
        unidad_temp = 'C' if (u and u[0] == 15) else 'F'

        sp_const = h(2782, 2, 'Constant setpoint (to work out the word order)')
        orden = cam.get('orden_palabras', 'auto')
        if orden not in ('baja-primero', 'alta-primero'):
            orden = 'baja-primero'
            if sp_const and sp_const[1] == 0 and sp_const[0] != 0:
                orden = 'alta-primero'
        out['orden_palabras'] = orden

        def f(direccion, que_es):
            r = h(direccion, 2, que_es)
            if not r:
                return None
            v = flotante(r[0], r[1]) if orden == 'baja-primero' else flotante(r[1], r[0])
            return v if math.isfinite(v) else None

        out['temp'] = a_celsius(f(2820, 'Loop 1: current value'), unidad_temp)
        out['temp_sp'] = a_celsius(f(2810, 'Loop 1: current setpoint'), unidad_temp)
        if cam.get('humedad', True):
            hv = f(2980, 'Loop 2: current value')
            hs = f(2970, 'Loop 2: current setpoint')
            out['hum'] = round(hv, 2) if hv is not None else None
            out['hum_sp'] = round(hs, 2) if hs is not None else None

        ep = h(16568, 1, 'Profile status (149 running, 146 paused)')
        estado_perfil = ep[0] if ep else None

        for i in range(8):
            r = h(1356 + 100 * i, 1, 'Alarm %d (7 high, 8 low, 28 error)' % (i + 1))
            if r is None:
                break
            if r[0] == 7:
                out['alarmas'].append('Alarm %d: high' % (i + 1))
            elif r[0] == 8:
                out['alarmas'].append('Alarm %d: low' % (i + 1))
            elif r[0] == 28:
                out['alarmas'].append('Alarm %d: error' % (i + 1))

        if estado_perfil in (149, 146):
            p = h(16588, 1, 'Profile number')
            s = h(16590, 1, 'Current step')
            r = h(16570, 3, 'Profile time left')
            rp = h(16622, 5, 'Step time left')
            if s:
                out['paso'] = s[0]
            if r:
                out['restante_total_s'] = r[2] * 3600 + r[0] * 60
            if rp:
                out['restante_paso_s'] = rp[4] * 3600 + rp[2] * 60 + rp[0]
            if p and 1 <= p[0] <= 40:
                nombre = h(16886 + (p[0] - 1) * 40, 20, 'Profile name')
                texto = ''.join(chr(v) for v in (nombre or []) if 32 <= v < 127).strip()
                out['perfil'] = ('Profile %d' % p[0]) + (' - ' + texto if texto else '')

    estados = {
        149: ('corriendo', 'Running profile'),
        146: ('pausa', 'Profile paused'),
        1783: ('esperando', 'Waiting for the start time'),
        252: ('terminada', 'Profile finished'),
        253: ('detenida', 'Profile ended manually'),
    }
    out['estado'], out['estado_texto'] = estados.get(estado_perfil, ('sin_perfil', 'No profile (in constant mode or off)'))
    out['alarma'] = bool(out['alarmas'])
    if unidad_temp == 'F':
        out['notas'].append('The F4T sends °F over Modbus (factory setting); converted to °C.')
    out['diagnostico'] = diag
    return out


# ------------------------------------------------------------------ controladores de texto

def _descartar(sock):
    sock.setblocking(False)
    try:
        while True:
            if not sock.recv(4096):
                break
    except (BlockingIOError, OSError):
        pass
    finally:
        sock.setblocking(True)


def _pregunta(sock, comando, terminador, espera):
    """Manda una pregunta y regresa la respuesta limpia, o None.

    Solo acepta preguntas: las de Thermotron terminan en "?" (STAT?) y las de VersaTenn empiezan con "?" (? C1).
    """
    c = comando.strip()
    if not (c.endswith('?') or c.startswith('?')):
        raise ValueError('Only queries are sent.')
    _descartar(sock)
    sock.sendall((comando + terminador).encode('ascii'))
    datos = b''
    limite = time.time() + espera
    gracia = None
    while True:
        ahora = time.time()
        if gracia is not None:
            if ahora > gracia:
                break
        elif ahora > limite:
            break
        sock.settimeout(0.05)
        try:
            trozo = sock.recv(1024)
            if not trozo:
                break
            datos += trozo
            if re.search(rb'[\r\n]', datos):
                gracia = time.time() + 0.2
        except socket.timeout:
            continue
    sock.settimeout(espera)
    lineas = [l.strip() for l in re.split(r'[\r\n]+', datos.decode('ascii', errors='replace')) if l.strip()]
    if not lineas:
        return None
    cmd = comando.strip()
    for i in range(len(lineas) - 1, -1, -1):     # algunos repiten la pregunta (eco) antes de la respuesta
        if lineas[i].startswith(cmd):
            resto = lineas[i][len(cmd):].strip()
            if resto:
                return resto
            return lineas[i + 1] if i + 1 < len(lineas) else None
    return lineas[-1]


def _conectar_texto(ip, puerto, pregunta, terminadores, espera):
    for term in terminadores:
        sock = abrir(ip, puerto, espera)
        time.sleep(0.3)                          # algunos mandan un saludo al conectar
        _descartar(sock)
        respuesta = _pregunta(sock, pregunta, term, min(espera, 1.5))
        if respuesta:
            return sock, term, respuesta
        sock.close()
    return None, None, None


def _numero(texto):
    if texto is None:
        return None
    m = re.search(r'[-+]?\d+(?:\.\d+)?', str(texto))
    return float(m.group(0)) if m else None


def _lapso(texto):
    if texto is None:
        return None
    m = re.search(r'(\d+):(\d{1,2})(?::(\d{1,2}))?', str(texto))
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)


MOTIVOS_PARO_THERMOTRON = {
    0: 'cold start', 1: 'running', 2: 'someone pressed STOP', 3: 'the test finished',
    4: 'stopped by external input', 5: 'stopped by computer command', 6: 'open sensor or thermocouple',
    7: 'process alarm', 8: 'System Monitor trip', 9: 'recovery after power failure',
    10: 'Therm-Alarm trip',
}


def leer_thermotron(cam, espera=3.0):
    out = nueva_lectura('Thermotron (TCP text commands)')
    ip, puerto = cam['ip'], int(cam.get('puerto', 8888))
    sock, term, iden = _conectar_texto(ip, puerto, 'IDEN?', ['\r', '\n', '\r\n'], espera)
    if sock is None:
        raise ErrorCamara("Port %d accepted the connection but the controller did not answer IDEN?. "
                          "Check on the controller that 'Enable Computer I/O' is turned on." % puerto)
    resp = {}
    try:
        for c in ('VRSN?', 'STAT?', 'SCOD?', 'PVAR1?', 'SETP1?', 'CCHR1?', 'PVAR2?', 'SETP2?', 'CCHR2?',
                  'ALRM1?', 'ALRM2?', 'PNAM?', 'INTN?', 'PTLF?', 'TLFT?'):
            resp[c] = _pregunta(sock, c, term, espera)
    finally:
        sock.close()
    out['identificacion'] = iden + (' (%s)' % resp['VRSN?'] if resp.get('VRSN?') else '')
    out['diagnostico'] = [{'nombre': 'IDEN?', 'valor': iden, 'hex': '', 'que_es': 'Identification', 'lectura': ''}] + [
        {'nombre': c, 'valor': '' if v is None else v, 'hex': '', 'que_es': '', 'lectura': ''} for c, v in resp.items()]

    u1 = resp.get('CCHR1?') or ''
    unidad1 = 'F' if u1.strip().upper().startswith('F') else 'C'
    out['temp'] = a_celsius(_numero(resp.get('PVAR1?')), unidad1)
    out['temp_sp'] = a_celsius(_numero(resp.get('SETP1?')), unidad1)
    u2 = resp.get('CCHR2?') or ''
    if '%' in u2 and cam.get('humedad', True):
        out['hum'] = _numero(resp.get('PVAR2?'))
        out['hum_sp'] = _numero(resp.get('SETP2?'))

    stat, scod = _numero(resp.get('STAT?')), _numero(resp.get('SCOD?'))
    s = int(stat) if stat is not None else -1
    sc = int(scod) if scod is not None else -1
    if s < 0:
        out['estado'], out['estado_texto'] = 'desconocido', 'Did not answer STAT?'
    elif s & 1:
        out['estado'], out['estado_texto'] = 'corriendo', 'Running program'
    elif s & 16:
        out['estado'], out['estado_texto'] = 'manual', 'Running in manual'
    elif s & 2:
        out['estado'], out['estado_texto'] = 'pausa', 'Paused (program)'
    elif s & 32:
        out['estado'], out['estado_texto'] = 'pausa', 'Paused (manual)'
    elif s & 4:
        out['estado'], out['estado_texto'] = 'pausa', 'Program suspended'
    elif sc == 3:
        out['estado'], out['estado_texto'] = 'terminada', 'The test finished'
    elif sc in (6, 7, 8, 10):
        out['estado'], out['estado_texto'] = 'falla', 'Stopped by a fault: %s' % MOTIVOS_PARO_THERMOTRON[sc]
    else:
        motivo = MOTIVOS_PARO_THERMOTRON.get(sc)
        out['estado'], out['estado_texto'] = 'detenida', 'Stopped' + (' (%s)' % motivo if motivo else '')

    if s >= 0 and (s & 7):
        out['perfil'] = resp.get('PNAM?') or None
        intervalo = _numero(resp.get('INTN?'))
        out['paso'] = int(intervalo) if intervalo is not None else None
        out['restante_total_s'] = _lapso(resp.get('PTLF?'))
        out['restante_paso_s'] = _lapso(resp.get('TLFT?'))

    for canal, clave in ((1, 'ALRM1?'), (2, 'ALRM2?')):
        valor = _numero(resp.get(clave))
        if valor is None:
            continue
        b = int(valor)
        if b & 1:
            out['alarmas'].append('Channel %d: low deviation' % canal)
        if b & 2:
            out['alarmas'].append('Channel %d: high deviation' % canal)
        if b & 16:
            out['alarmas'].append('Channel %d: low process' % canal)
        if b & 32:
            out['alarmas'].append('Channel %d: high process' % canal)
    out['alarma'] = bool(out['alarmas'])
    if unidad1 == 'F':
        out['notas'].append('The controller reports in °F; converted to °C.')
    return out


BITS_ALARMA_VERSATENN = {
    1: 'communication port / Olympic board', 2: 'sensor 1', 3: 'sensor 2', 4: 'sensor 3',
    5: 'sensor 4', 6: 'sensor 5', 7: 'sensor 6', 8: 'Olympic board reset',
    9: 'low storage space', 10: 'low program memory', 11: 'Watlow alarm',
    12: 'channel 1 high', 13: 'channel 1 low', 14: 'channel 2 high', 15: 'channel 2 low',
    16: 'channel 3 high', 17: 'channel 3 low', 18: 'PID process fault', 19: 'bad sensor reading',
}


def _numero_vt(texto):
    if texto is None or re.search(r'(?i)\boff\b|error|invalid', str(texto)):
        return None
    return _numero(texto)


def leer_versatenn(cam, espera=3.0):
    out = nueva_lectura('Tenney VersaTenn V (TCP text commands)')
    ip, puerto = cam['ip'], int(cam.get('puerto', 5000))
    sock, term, idn = _conectar_texto(ip, puerto, '*IDN?', ['\r\n', '\r', '\n'], espera)
    if sock is None:
        raise ErrorCamara('Port %d accepted the connection but the controller did not answer *IDN?. '
                          'Check under COMM > TCP/IP Server that it is set to Enabled.' % puerto)
    resp = {}
    try:
        for c in ('? CF', '? C1', '? SP1', '? C2', '? SP2', '? ON', '? RUN', '? ALM'):
            resp[c] = _pregunta(sock, c, term, espera)
    finally:
        sock.close()
    out['identificacion'] = idn
    out['diagnostico'] = [{'nombre': '*IDN?', 'valor': idn, 'hex': '', 'que_es': 'Identification', 'lectura': ''}] + [
        {'nombre': c, 'valor': '' if v is None else v, 'hex': '', 'que_es': '', 'lectura': ''} for c, v in resp.items()]

    unidad = 'F' if _numero_vt(resp.get('? CF')) == 1 else 'C'
    out['temp'] = a_celsius(_numero_vt(resp.get('? C1')), unidad)
    out['temp_sp'] = a_celsius(_numero_vt(resp.get('? SP1')), unidad)
    c2 = _numero_vt(resp.get('? C2'))
    if c2 is not None and cam.get('humedad', True):
        out['hum'] = c2
        out['hum_sp'] = _numero_vt(resp.get('? SP2'))
    corrida = _numero_vt(resp.get('? RUN'))
    encendida = _numero_vt(resp.get('? ON'))
    if corrida == 1:
        out['estado'], out['estado_texto'] = 'corriendo', 'Running program'
    elif corrida == 2:
        out['estado'], out['estado_texto'] = 'pausa', 'Program paused'
    elif corrida == 3:
        out['estado'], out['estado_texto'] = 'manual', 'Running in constant mode'
    elif corrida == 0:
        out['estado'], out['estado_texto'] = ('sin_perfil', 'On, without a program') if encendida == 1 else ('detenida', 'Stopped or off')
    alm = resp.get('? ALM')
    if alm:
        partes = [p.strip() for p in alm.split(',')]
        activas = _numero(partes[1]) if len(partes) >= 2 else None
        if activas:
            nombres = []
            if len(partes) >= 3:
                try:
                    bits = int(partes[2], 16)
                    nombres = [n for k, n in sorted(BITS_ALARMA_VERSATENN.items()) if bits & (1 << (k - 1))]
                except ValueError:
                    pass
            out['alarmas'] = nombres or ['%d alarm(s) active' % int(activas)]
    out['alarma'] = bool(out['alarmas'])
    if unidad == 'F':
        out['notas'].append('The controller reports in °F; converted to °C.')
    return out


LECTORES = {
    'smart12': leer_smart12,
    'f4t': leer_f4t,
    'thermotron': leer_thermotron,
    'versatenn': leer_versatenn,
}


def leer(cam, espera=3.0):
    """Lee una cámara según su "tipo". Lanza ErrorCamara si no se pudo."""
    tipo = cam.get('tipo')
    if tipo not in LECTORES:
        raise ErrorCamara('Unknown controller type: %r. Use one of: %s.' % (tipo, ', '.join(TIPOS)))
    try:
        return LECTORES[tipo](cam, espera)
    except ErrorCamara:
        raise
    except (OSError, struct.error) as exc:
        raise ErrorCamara('Communication with %s failed (%s).' % (cam.get('ip'), exc))
