#!/usr/bin/env python3
"""
Cámara Smart 1.2 de mentira, para practicar con el monitor sin estar junto a la cámara.

Contesta como el controlador TPS Smart 1.2 (Modbus TCP, con el mapa del manual de TPS) y simula una
cámara con perfiles de verdad: rampas, pasos que mantienen la condición, pausa y fin. Acepta las
mismas órdenes que el monitor puede mandar (escoger, cargar, arrancar, pausar, reanudar y parar) y
rechaza cualquier otra escritura avisándolo en pantalla.

  python3 simulador_smart12.py                         escucha en 127.0.0.1, puerto 1502; corre "85-85 TEST"
  python3 simulador_smart12.py --estado detenida       empieza parada (corriendo, pausa, manual o detenida)
  python3 simulador_smart12.py --alarma                enciende una alarma alta de temperatura
  python3 simulador_smart12.py --alarma-en 60          enciende la alarma a los 60 segundos
  python3 simulador_smart12.py --termina-en 120        el perfil termina a los 120 segundos
  python3 simulador_smart12.py --desviacion-en 150     a los 150 s de arrancar el perfil, la temperatura se sale 3.5 °C
  python3 simulador_smart12.py --solo-lectura          rechaza también las órdenes (prueba ese error)
  python3 simulador_smart12.py --orden alta-primero    manda los números al revés (prueba el modo auto)
  python3 simulador_smart12.py --unit 2                solo contesta al Unit ID 2 (prueba un Unit ID mal puesto)

Para probar el control y el reporte rápido: --estado detenida y, desde la página, arrancar "DEMO 6 MIN".

Y en otra Terminal:  python3 monitor_camaras.py --config camaras_simulador.json
"""
import argparse
import datetime
import math
import random
import socketserver
import struct
import threading
import time

# Perfiles: lista de pasos (tipo, segundos, setpoint de temperatura, setpoint de humedad o None)
PERFILES = {
    '85-85 TEST': [('rampa', 1800, 85.0, 85.0), ('mantener', 14400, 85.0, 85.0)],
    'CICLO -40 A 85': [('rampa', 1800, -40.0, None), ('mantener', 3600, -40.0, None),
                       ('rampa', 3600, 85.0, None), ('mantener', 3600, 85.0, None)],
    'ALMACEN 48H': [('rampa', 1200, 60.0, 30.0), ('mantener', 172800, 60.0, 30.0)],
    'ARRANQUE FRIO': [('rampa', 1500, -20.0, None), ('mantener', 7200, -20.0, None)],
    'DEMO 6 MIN': [('rampa', 120, 45.0, 55.0), ('mantener', 180, 45.0, 55.0), ('rampa', 60, 30.0, 45.0)],
}
PROGRAMAS = ['85-85 TEST', 'CICLO -40 A 85', 'ALMACEN 48H', 'ARRANQUE FRIO', 'DEMO 6 MIN']
REPOSO = (25.0, 50.0)
AMBIENTE = (23.4, 41.0)
TIPO_PASO = {'rampa': 1, 'mantener': 2}
ESCRITURAS_PERMITIDAS = {40170, 40198, 40199, 40001, 40008}


def palabras(valor, orden):
    baja, alta = struct.unpack('<HH', struct.pack('<f', valor))
    return (baja, alta) if orden == 'baja-primero' else (alta, baja)


def texto_a_registros(texto, cantidad):
    datos = texto.encode('ascii')[:cantidad * 2].ljust(cantidad * 2, b'\0')
    return [datos[2 * i] | (datos[2 * i + 1] << 8) for i in range(cantidad)]   # byte bajo primero


class CamaraSimulada:
    def __init__(self, estado, alarma, orden, termina_en=None, alarma_en=None, desviacion_en=None,
                 desviacion_dura=900, solo_lectura=False, escala=1.0):
        self.lock = threading.Lock()
        self.escala = max(0.01, float(escala))     # < 1 acorta los perfiles (para pruebas rápidas)
        self.orden = orden
        self.alarma_fija = alarma
        self.alarma_en = alarma_en
        self.termina_en = termina_en
        self.desviacion_en = desviacion_en
        self.desviacion_dura = desviacion_dura
        self.solo_lectura = solo_lectura
        self.creado = time.time()
        self.ultimo = self.creado
        self.estado = 'detenida'
        self.escogido = 1
        self.cargado = ''
        self.perfil_t = 0.0                # segundos que lleva el perfil (sin contar pausas)
        self.sp_inicio = REPOSO            # setpoint al empezar el paso actual
        self.pv_t, self.pv_h = AMBIENTE
        self.holding = {40001: 0, 40008: 0}
        self.arranque = self.creado        # hora en que arrancó el perfil (para --desviacion-en)
        if estado in ('corriendo', 'pausa'):
            self.cargado = '85-85 TEST'
            self.perfil_t = 1800 + 4530    # paso 2, 1:15:30 adentro, como antes
            self.estado = estado
            self.pv_t, self.pv_h = 84.7, 84.4
        elif estado == 'manual':
            self.estado = 'manual'
            self.pv_t, self.pv_h = REPOSO[0] - 0.2, REPOSO[1] - 0.5

    # --- perfil
    def _paso(self):
        """(número de paso, tipo, transcurrido, programado, sp_t, sp_h) del perfil cargado en self.perfil_t."""
        pasos = PERFILES.get(self.cargado) or []
        t = self.perfil_t
        sp_t, sp_h = REPOSO
        for i, (tipo, dur, obj_t, obj_h) in enumerate(pasos):
            dur = dur * self.escala
            obj_h = sp_h if obj_h is None else obj_h
            if t < dur:
                if tipo == 'rampa':
                    f = t / dur
                    return i + 1, tipo, t, dur, sp_t + (obj_t - sp_t) * f, sp_h + (obj_h - sp_h) * f
                return i + 1, tipo, t, dur, obj_t, obj_h
            t -= dur
            sp_t, sp_h = obj_t, obj_h
        return None

    def _avanzar(self):
        ahora = time.time()
        dt = max(0.0, min(ahora - self.ultimo, 30.0))
        self.ultimo = ahora
        t_sim = ahora - self.creado
        if self.estado == 'corriendo':
            self.perfil_t += dt
            if self._paso() is None:
                print('Simulador: terminó el perfil «%s».' % self.cargado, flush=True)
                self.estado = 'detenida'
        if self.termina_en is not None and t_sim >= self.termina_en and self.estado in ('corriendo', 'pausa'):
            self.estado = 'detenida'
            self.termina_en = None
        # setpoint de ahora
        if self.estado in ('corriendo', 'pausa') and self._paso():
            n, tipo, trans, prog, sp_t, sp_h = self._paso()
        else:
            n = tipo = trans = prog = None
            sp_t, sp_h = REPOSO
        # la lectura se acerca al setpoint (o al ambiente si está detenida) con un límite de rapidez
        objetivo = (sp_t, sp_h) if self.estado in ('corriendo', 'pausa', 'manual') else AMBIENTE
        for i, rapidez in ((0, 12.0 / self.escala), (1, 15.0 / self.escala)):   # °C/min y %HR/min
            actual = (self.pv_t, self.pv_h)[i]
            diferencia = objetivo[i] - actual
            paso = max(-rapidez * dt / 60, min(rapidez * dt / 60, diferencia * (1 - math.exp(-dt / (20 * self.escala)))))
            if i == 0:
                self.pv_t = actual + paso
            else:
                self.pv_h = actual + paso
        return n, tipo, trans, prog, sp_t, sp_h, t_sim

    # --- registros que lee el monitor
    def registros(self):
        with self.lock:
            n, tipo, trans, prog, sp_t, sp_h, t_sim = self._avanzar()
            alarma = self.alarma_fija or (self.alarma_en is not None and t_sim >= self.alarma_en)
            pv_t = self.pv_t + 0.15 * math.sin(t_sim / 45) + random.uniform(-0.05, 0.05)
            pv_h = self.pv_h + 0.5 * math.sin(t_sim / 60) + random.uniform(-0.2, 0.2)
            desde_arranque = time.time() - self.arranque
            if self.desviacion_en is not None and self.estado == 'corriendo' \
                    and self.desviacion_en <= desde_arranque < self.desviacion_en + self.desviacion_dura:
                pv_t += 3.5
            if alarma:
                pv_t = sp_t + 6.2
            r = [0] * 200                      # r[0] es el registro 30001

            def pon(reg, v):
                r[reg - 30001] = int(v) & 0xFFFF

            def pon_numero(reg, v):
                a, b = palabras(v, self.orden)
                pon(reg, a)
                pon(reg + 1, b)

            pon_numero(30011, sp_t)
            pon_numero(30013, pv_t)
            pon_numero(30015, 35.0 + 5 * math.sin(t_sim / 30))
            pon_numero(30017, sp_h)
            pon_numero(30019, pv_h)
            pon_numero(30021, 20.0)
            pon(30001, 4 if self.estado == 'manual' else 0)           # bit 2: modo manual encendido
            pon(30004, (1 | 4) if alarma else 0)                        # bit 0 general, bit 2 alta de temperatura
            pon(30008, {'corriendo': 1, 'pausa': 3}.get(self.estado, 0))   # bit 0 corriendo, bit 1 pausa
            if n is not None:
                trans = int(trans)
                pon(30053, n)
                pon(30054, TIPO_PASO[tipo])
                pon(30055, 1)
                pon(30056, trans // 3600)
                pon(30057, trans % 3600 // 60)
                pon(30058, trans % 60)
                pon(30059, prog // 3600)
                pon(30060, prog % 3600 // 60)
                pon(30061, prog % 60)
            for i, v in enumerate(texto_a_registros(self.cargado, 15)):    # perfil corriendo o cargado
                pon(30064 + i, v)
            for i, v in enumerate(texto_a_registros(PROGRAMAS[self.escogido - 1] if 1 <= self.escogido <= len(PROGRAMAS) else '', 15)):
                pon(30080 + i, v)                                          # perfil escogido
            for k, nombre in enumerate(PROGRAMAS[:5]):                      # lista de programas guardados
                for i, v in enumerate(texto_a_registros(nombre, 15)):
                    pon(30095 + k * 15 + i, v)
            pon(30170, self.escogido)
            ahora = datetime.datetime.now()
            for reg, v in zip(range(30171, 30177), (ahora.month, ahora.day, ahora.year, ahora.hour, ahora.minute, ahora.second)):
                pon(reg, v)
            return r

    # --- órdenes (las mismas que permite el monitor)
    def escribir(self, registro, valor):
        """Regresa None si se aceptó, o el código de excepción Modbus."""
        with self.lock:
            self._avanzar()
            if self.solo_lectura or registro not in ESCRITURAS_PERMITIDAS:
                print('¡ATENCIÓN! Se rechazó una escritura en el registro %d (valor %d).' % (registro, valor), flush=True)
                return 2 if not self.solo_lectura else 1
            if registro == 40170:
                if not 1 <= valor <= len(PROGRAMAS):
                    return 3
                self.escogido = valor
                print('Simulador: se escogió el perfil %d «%s».' % (valor, PROGRAMAS[valor - 1]), flush=True)
                return None
            if registro in (40198, 40199):
                return None
            anterior = self.holding.get(registro, 0)
            self.holding[registro] = valor
            subieron = valor & ~anterior
            if registro == 40001 and subieron & (1 << 7):
                if self.estado in ('corriendo', 'pausa'):
                    print('Simulador: no se carga un perfil con otro corriendo.', flush=True)
                else:
                    self.cargado = PROGRAMAS[self.escogido - 1]
                    self.perfil_t = 0.0
                    print('Simulador: perfil «%s» cargado.' % self.cargado, flush=True)
            if registro == 40008:
                if subieron & (1 << 2) and self.cargado and self.estado not in ('corriendo', 'pausa'):
                    self.perfil_t = 0.0
                    self.arranque = time.time()
                    self.estado = 'corriendo'
                    print('Simulador: arrancó «%s».' % self.cargado, flush=True)
                if subieron & (1 << 5) and self.estado == 'corriendo':
                    self.estado = 'pausa'
                    print('Simulador: en pausa.', flush=True)
                if subieron & (1 << 4) and self.estado == 'pausa':
                    self.estado = 'corriendo'
                    print('Simulador: sigue corriendo.', flush=True)
                if subieron & (1 << 3) and self.estado in ('corriendo', 'pausa'):
                    self.estado = 'detenida'
                    print('Simulador: perfil parado.', flush=True)
            return None


def recibir(sock, n):
    datos = b''
    while len(datos) < n:
        trozo = sock.recv(n - len(datos))
        if not trozo:
            raise ConnectionError
        datos += trozo
    return datos


class Manejador(socketserver.BaseRequestHandler):
    camara = None
    unit = None

    def responder_excepcion(self, tid, unidad, funcion, codigo):
        self.request.sendall(struct.pack('>HHHBBB', tid, 0, 3, unidad, funcion | 0x80, codigo))

    def handle(self):
        s = self.request
        s.settimeout(60)
        while True:
            try:
                tid, _proto, largo, unidad = struct.unpack('>HHHB', recibir(s, 7))
                pdu = recibir(s, largo - 1)
            except (OSError, ConnectionError, struct.error):
                return
            funcion = pdu[0]
            if self.unit is not None and unidad != self.unit:
                self.responder_excepcion(tid, unidad, funcion, 11)
                continue
            if funcion == 6:                                   # escribir un registro
                direccion, valor = struct.unpack('>HH', pdu[1:5])
                codigo = self.camara.escribir(40001 + direccion, valor)
                if codigo:
                    self.responder_excepcion(tid, unidad, funcion, codigo)
                else:
                    s.sendall(struct.pack('>HHHB', tid, 0, 6, unidad) + pdu[:5])
                continue
            if funcion in (5, 15, 16, 22, 23):
                print('¡ATENCIÓN! Algo intentó escribir con la función %d. Se rechazó.' % funcion, flush=True)
                self.responder_excepcion(tid, unidad, funcion, 1)
                continue
            if funcion != 4:
                self.responder_excepcion(tid, unidad, funcion, 1)
                continue
            inicio, cantidad = struct.unpack('>HH', pdu[1:5])
            regs = self.camara.registros()
            if not 1 <= cantidad <= 125 or inicio + cantidad > len(regs):
                self.responder_excepcion(tid, unidad, funcion, 2)
                continue
            datos = b''.join(struct.pack('>H', v) for v in regs[inicio:inicio + cantidad])
            s.sendall(struct.pack('>HHHBBB', tid, 0, 3 + len(datos), unidad, 4, len(datos)) + datos)


class Servidor(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description='Simulador de un controlador TPS Smart 1.2.')
    ap.add_argument('--ip', default='127.0.0.1')
    ap.add_argument('--puerto', type=int, default=1502)
    ap.add_argument('--estado', default='corriendo', choices=['corriendo', 'pausa', 'manual', 'detenida'])
    ap.add_argument('--alarma', action='store_true')
    ap.add_argument('--orden', default='baja-primero', choices=['baja-primero', 'alta-primero'])
    ap.add_argument('--unit', type=int, default=None, help='solo contesta a este Unit ID')
    ap.add_argument('--termina-en', type=float, default=None, metavar='SEGUNDOS', help='el perfil termina después de tantos segundos')
    ap.add_argument('--alarma-en', type=float, default=None, metavar='SEGUNDOS', help='enciende la alarma después de tantos segundos')
    ap.add_argument('--desviacion-en', type=float, default=None, metavar='SEGUNDOS',
                    help='a partir de ahí la temperatura se sale 3.5 °C del setpoint')
    ap.add_argument('--desviacion-dura', type=float, default=900, metavar='SEGUNDOS', help='cuánto dura la desviación (900)')
    ap.add_argument('--solo-lectura', action='store_true', help='rechaza también las órdenes de perfil')
    ap.add_argument('--escala-tiempo', type=float, default=1.0, metavar='F',
                    help='multiplica la duración de los perfiles (0.1 = diez veces más cortos)')
    args = ap.parse_args()

    Manejador.camara = CamaraSimulada(args.estado, args.alarma, args.orden, args.termina_en, args.alarma_en,
                                      args.desviacion_en, args.desviacion_dura, args.solo_lectura, args.escala_tiempo)
    Manejador.unit = args.unit
    with Servidor((args.ip, args.puerto), Manejador) as srv:
        print('Simulador Smart 1.2 listo en %s:%d · estado: %s%s. Ctrl + C para salir.'
              % (args.ip, args.puerto, args.estado, ', con alarma' if args.alarma else ''), flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print('\nSimulador detenido.')


if __name__ == '__main__':
    main()
