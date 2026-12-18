#!/usr/bin/env python3
"""
Alarma de desviación del monitor (propuesta B). Solo avisa: no le cambia nada a la cámara.

Avisa cuando la temperatura o la humedad se alejan del setpoint más de lo tolerado, durante un
rato seguido, una vez que la cámara ya llegó a la condición. Cómo decide, canal por canal:
  - Cuenta con la cámara corriendo un perfil o en modo manual. En pausa se congela: al reanudar
    sigue donde iba. Si la cámara se para, empieza de cero.
  - Si el setpoint cambió desde la lectura anterior, la cámara está en rampa o cambió de paso:
    no cuenta y espera a que la lectura entre a la tolerancia ("esperando").
  - Si con el setpoint quieto la lectura no llega a la tolerancia en el tiempo para llegar
    (de fábrica 120 min), también se avisa: la cámara no está alcanzando la condición.
  - Ya dentro de la tolerancia, con el setpoint quieto, queda "vigilando".
  - Si se sale y sigue afuera los minutos configurados, es una desviación: se avisa una vez.
  - Cuando regresa a la tolerancia dos lecturas seguidas, o cambia el setpoint, se avisa el fin.
La misma lógica cuenta los minutos fuera de tolerancia del reporte de cada prueba.

Tolerancias:
  - De fábrica: ±2 °C, ±5 %HR, 10 minutos seguidos y 120 minutos para llegar.
  - Por cámara: "desviacion" en camaras.json, por ejemplo {"temp": 1.5, "hum": 3, "minutos": 5, "llegar": 90}.
  - Por prueba: desde la página de la cámara; se borra sola cuando termina la prueba.
"""
import json
import os
import time

DE_FABRICA = {'activa': True, 'temp': 2.0, 'hum': 5.0, 'minutos': 10, 'llegar': 120}
LIMITES = {'temp': (0.1, 50.0), 'hum': (0.5, 50.0), 'minutos': (1, 240), 'llegar': (5, 1440)}
ENTEROS = ('minutos', 'llegar')
CANALES = (
    ('temp', 'temp_sp', '°C', 'Temperature', 'temperature'),
    ('hum', 'hum_sp', '%RH', 'Humidity', 'humidity'),
)
CAMBIO_SP = 0.05                 # un cambio de setpoint mayor que esto es rampa o cambio de paso
EN_CONDICION = ('corriendo', 'manual')
EN_PERFIL = ('corriendo', 'pausa')
LECTURAS_PARA_REGRESAR = 2


class ErrorTolerancia(ValueError):
    """Tolerancia mal escrita, con un mensaje entendible."""


def validar(datos, parcial=False):
    """Revisa una tolerancia (de la página o de camaras.json). Regresa un dict limpio."""
    salida = {}
    for clave, (minimo, maximo) in LIMITES.items():
        v = datos.get(clave)
        if v in (None, ''):
            if parcial:
                continue
            v = DE_FABRICA[clave]
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ErrorTolerancia('The %s tolerance must be a number.' % clave)
        if not minimo <= v <= maximo:
            raise ErrorTolerancia('The %s tolerance goes from %g to %g.' % (clave, minimo, maximo))
        salida[clave] = int(v) if clave in ENTEROS else round(v, 2)
    if 'activa' in datos:
        salida['activa'] = bool(datos['activa'])
    return salida


def tolerancia_de(conf_camara, prueba=None):
    t = dict(DE_FABRICA)
    try:
        t.update(validar(conf_camara.get('desviacion') or {}, parcial=True))
    except ErrorTolerancia:
        pass
    t['origen'] = 'cámara' if conf_camara.get('desviacion') else 'factory default'
    if prueba:
        t.update({k: prueba[k] for k in ('temp', 'hum', 'minutos') if prueba.get(k) is not None})
        t['origen'] = 'prueba'
        t['quien'] = prueba.get('quien')
    return t


class Canal:
    """Estado de un canal (temperatura o humedad): sin_datos, esperando, vigilando, fuera o desviacion."""

    def __init__(self):
        self.reiniciar()

    def reiniciar(self):
        self.estado = 'sin_datos'
        self.sp = None
        self.sp_ref = None               # setpoint con el que empezó la salida de tolerancia
        self.fuera_desde = None
        self.esperando_desde = None
        self.dentro_seguidas = 0
        self.max_dif = 0.0
        self.ultima_dif = None
        self.motivo = None

    def paso(self, t, pv, sp, tol, segundos, segundos_llegar=None):
        """Avanza con una lectura. Regresa ('inicio' | 'fin' | None, motivo)."""
        if pv is None or sp is None:
            return None, None
        dif = pv - sp
        self.ultima_dif = dif
        dentro = abs(dif) <= tol
        cambio = self.sp is None or abs(sp - self.sp) > CAMBIO_SP
        sp_anterior = self.sp
        self.sp = sp
        if cambio:
            evento = ('fin', 'the setpoint changed') if self.estado == 'desviacion' else (None, None)
            self.estado = 'esperando' if sp_anterior is not None or not dentro else 'vigilando'
            self.esperando_desde = t
            self.fuera_desde = None
            self.dentro_seguidas = 0
            return evento
        if self.estado in ('sin_datos', 'esperando'):
            if dentro:
                self.estado = 'vigilando'
                return None, None
            if self.esperando_desde is None:
                self.esperando_desde = t
            if segundos_llegar and t - self.esperando_desde >= segundos_llegar:
                # Con el setpoint quieto, la lectura nunca llegó: también es desviación
                self.estado = 'desviacion'
                self.fuera_desde = self.esperando_desde
                self.sp_ref = sp
                self.max_dif = dif
                self.dentro_seguidas = 0
                self.motivo = 'did not reach the condition'
                return 'inicio', self.motivo
            return None, None
        if self.estado == 'vigilando':
            if not dentro:
                self.estado = 'fuera'
                self.fuera_desde = t
                self.max_dif = dif
                self.sp_ref = sp
            return None, None
        if self.estado == 'fuera':
            if dentro:
                self.estado = 'vigilando'
                self.fuera_desde = None
                return None, None
            if abs(dif) > abs(self.max_dif):
                self.max_dif = dif
            if t - self.fuera_desde >= segundos:
                self.estado = 'desviacion'
                self.dentro_seguidas = 0
                self.motivo = None
                return 'inicio', None
            return None, None
        # desviacion
        if abs(dif) > abs(self.max_dif):
            self.max_dif = dif
        if dentro:
            self.dentro_seguidas += 1
            if self.dentro_seguidas >= LECTURAS_PARA_REGRESAR:
                self.estado = 'vigilando'
                llego = self.motivo == 'did not reach the condition'
                self.motivo = None
                return 'fin', 'reached the condition' if llego else 'back within tolerance'
        else:
            self.dentro_seguidas = 0
        return None, None

    def cuenta(self):
        """True si este momento cuenta como fuera de tolerancia (ya vigilando, no en rampa)."""
        return self.estado in ('fuera', 'desviacion')


class Desviacion:
    """Vigila una cámara. alimentar() regresa la lista de eventos para avisar."""

    def __init__(self, conf_camara, carpeta):
        self.conf = conf_camara
        self.ruta_prueba = os.path.join(carpeta, 'tolerancia_prueba.json')
        self.ruta_historial = os.path.join(carpeta, 'desviaciones.csv')
        self.canales = {c[0]: Canal() for c in CANALES}
        self.desde = {}
        self.prueba = self._leer_prueba()
        self.anterior = None
        self.en_perfil_seguidas = 0
        self.fuera_de_perfil_seguidas = 0
        self.recientes = []

    # --- tolerancia de la prueba actual
    def _leer_prueba(self):
        try:
            with open(self.ruta_prueba, encoding='utf-8') as f:
                d = json.load(f)
            return d if isinstance(d, dict) else None
        except (OSError, ValueError):
            return None

    def poner_prueba(self, datos, quien):
        quien = str(quien or '').strip()[:60]
        if not quien:
            raise ErrorTolerancia('Enter your name so we know who changed the tolerance.')
        limpio = validar(datos)
        limpio.update(quien=quien, cuando=time.time())
        tmp = self.ruta_prueba + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(limpio, f, ensure_ascii=False)
        os.replace(tmp, self.ruta_prueba)
        self.prueba = limpio
        return self.tolerancia()

    def quitar_prueba(self, guardar_anterior=False):
        if guardar_anterior and self.prueba:
            self.anterior = (time.time(), self.tolerancia())
        self.prueba = None
        try:
            os.remove(self.ruta_prueba)
        except OSError:
            pass
        return self.tolerancia()

    def tolerancia(self):
        return tolerancia_de(self.conf, self.prueba)

    def tolerancia_reporte(self):
        """La de la prueba que acaba de terminar, aunque ya se haya borrado sola."""
        if self.prueba:
            return self.tolerancia()
        if self.anterior and time.time() - self.anterior[0] < 1800:
            return self.anterior[1]
        return self.tolerancia()

    # --- cada lectura
    def alimentar(self, l):
        tol = self.tolerancia()
        eventos = []
        if l.get('conexion') != 'ok':
            return eventos
        estado = l.get('estado')
        # La tolerancia "de esta prueba" se borra cuando la prueba termina
        if estado in EN_PERFIL:
            self.en_perfil_seguidas += 1
            self.fuera_de_perfil_seguidas = 0
        else:
            self.fuera_de_perfil_seguidas += 1
            if self.fuera_de_perfil_seguidas == 2 and self.en_perfil_seguidas and self.prueba:
                self.quitar_prueba(guardar_anterior=True)
                tol = self.tolerancia()
            if self.fuera_de_perfil_seguidas >= 2:
                self.en_perfil_seguidas = 0
        if estado == 'pausa' and tol.get('activa', True):
            return eventos                 # en pausa se congela; al reanudar sigue donde iba
        if not tol.get('activa', True) or estado not in EN_CONDICION:
            for nombre, canal in self.canales.items():
                if canal.estado == 'desviacion':
                    eventos.append(self._evento('fin', nombre, l, tol, 'the chamber stopped running'))
                canal.reiniciar()
            return eventos
        for nombre, sp_clave, unidad, _titulo, _palabra in CANALES:
            canal = self.canales[nombre]
            antes = canal.estado
            tipo, motivo = canal.paso(l['hora'], l.get(nombre), l.get(sp_clave), tol[nombre], tol['minutos'] * 60,
                                      tol.get('llegar', DE_FABRICA['llegar']) * 60)
            if canal.estado in ('fuera', 'desviacion') and antes not in ('fuera', 'desviacion'):
                self.desde[nombre] = canal.fuera_desde
            if tipo:
                eventos.append(self._evento(tipo, nombre, l, tol, motivo))
        return eventos

    def _evento(self, tipo, nombre, l, tol, motivo):
        canal = self.canales[nombre]
        desde = self.desde.get(nombre) or canal.fuera_desde or l['hora']
        ev = {'tipo': tipo, 'canal': nombre, 'hora': l['hora'], 'desde': desde,
              'valor': l.get(nombre), 'sp': canal.sp_ref if canal.sp_ref is not None else canal.sp,
              'max_dif': round(canal.max_dif, 2),
              'tolerancia': tol[nombre], 'minutos_tolerancia': tol['minutos'], 'motivo': motivo,
              'perfil': l.get('perfil'), 'paso': l.get('paso')}
        if tipo == 'fin':
            ev['minutos'] = round((l['hora'] - desde) / 60, 1)
            self._guardar_historial(ev)
            self.desde.pop(nombre, None)
        self.recientes = (self.recientes + [ev])[-20:]
        return ev

    def _guardar_historial(self, ev):
        nueva = not os.path.exists(self.ruta_historial)
        try:
            with open(self.ruta_historial, 'a', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                if nueva:
                    f.write('inicio,fin,canal,setpoint,diferencia_maxima,tolerancia,minutos,perfil,motivo\n')
                f.write('%s,%s,%s,%s,%s,%s,%s,"%s","%s"\n' % (
                    time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ev['desde'])),
                    time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ev['hora'])),
                    ev['canal'], ev['sp'], ev['max_dif'], ev['tolerancia'], ev['minutos'],
                    (ev.get('perfil') or '').replace('"', "'"), (ev.get('motivo') or '').replace('"', "'")))
        except OSError:
            pass

    def resumen(self):
        """Lo que muestra la página."""
        tol = self.tolerancia()
        canales = {}
        for nombre, canal in self.canales.items():
            canales[nombre] = {'estado': canal.estado, 'desde': self.desde.get(nombre) if canal.cuenta() else None,
                               'diferencia': None if canal.ultima_dif is None else round(canal.ultima_dif, 2),
                               'max_dif': round(canal.max_dif, 2) if canal.cuenta() else None}
        return {'tolerancia': tol, 'canales': canales,
                'en_desviacion': any(c.estado == 'desviacion' for c in self.canales.values()),
                'recientes': list(reversed(self.recientes[-8:]))}


def analizar(filas, tol, segundos_por_fila=60):
    """Para el reporte: recorre renglones guardados y cuenta minutos fuera de tolerancia y desviaciones.

    filas: lista de dicts con t, estado, temp, temp_sp, hum, hum_sp (en orden de tiempo)."""
    canales = {c[0]: Canal() for c in CANALES}
    fuera = {c[0]: 0.0 for c in CANALES}
    afuera_antes = {c[0]: False for c in CANALES}     # el renglón anterior estaba fuera de tolerancia, ya vigilando
    desviaciones = []
    abiertas = {}
    anterior = None
    for f in filas:
        if f.get('conexion', 'ok') != 'ok' or f.get('estado') == 'sin_conexion':
            continue                       # sin datos: ni empieza ni termina nada
        paso_s = segundos_por_fila if anterior is None else min(max(f['t'] - anterior, 0), 3 * segundos_por_fila)
        anterior = f['t']
        if f.get('estado') == 'pausa':
            continue                       # en pausa se congela, igual que la alarma en vivo
        if f.get('estado') not in EN_CONDICION:
            for nombre, canal in canales.items():
                if nombre in abiertas:
                    desviaciones.append(dict(abiertas.pop(nombre), fin=f['t'], motivo='the chamber stopped running'))
                canal.reiniciar()
                afuera_antes[nombre] = False
            continue
        for nombre, sp_clave, _u, _t, _p in CANALES:
            canal = canales[nombre]
            if afuera_antes[nombre]:
                fuera[nombre] += paso_s
            tipo, motivo = canal.paso(f['t'], f.get(nombre), f.get(sp_clave), tol[nombre], tol['minutos'] * 60,
                                      tol.get('llegar', DE_FABRICA['llegar']) * 60)
            v, sp = f.get(nombre), f.get(sp_clave)
            afuera_antes[nombre] = canal.cuenta() and v is not None and sp is not None and abs(v - sp) > tol[nombre]
            if tipo == 'inicio':
                abiertas[nombre] = {'canal': nombre, 'inicio': canal.fuera_desde, 'sp': canal.sp_ref, 'causa': motivo}
            elif tipo == 'fin' and nombre in abiertas:
                desviaciones.append(dict(abiertas.pop(nombre), fin=f['t'], max_dif=round(canal.max_dif, 2), motivo=motivo))
            if nombre in abiertas:
                abiertas[nombre]['max_dif'] = round(canal.max_dif, 2)
    for nombre, d in abiertas.items():
        desviaciones.append(dict(d, fin=anterior, motivo='still going when the report ended'))
    return {'minutos_fuera': {k: round(v / 60, 1) for k, v in fuera.items()}, 'desviaciones': desviaciones}
