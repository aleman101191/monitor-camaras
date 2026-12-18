#!/usr/bin/env python3
"""
Uso de las cámaras y tiempos de respuesta. Todo sale del historial que ya guarda el monitor.

  - Uso: cuántos minutos pasó cada cámara corriendo, en pausa, en manual, detenida o sin conexión,
    cuántas pruebas arrancaron y cuántas veces entró en alarma. Un renglón del CSV = un minuto.
  - Tiempos de respuesta: cuando el setpoint de temperatura brinca 5 °C o más, mide cuánto tarda la
    cámara en llegar a 1 °C del nuevo setpoint y lo compara con sus propias veces anteriores.
"""
import csv
import datetime
import json
import os
import statistics
import time

CATEGORIAS = ('corriendo', 'pausa', 'manual', 'detenida', 'falla', 'sin_conexion')
CAMPOS_RESPUESTA = ['inicio', 'fin', 'direccion', 'sp_desde', 'sp_hasta', 'temp_inicio', 'minutos',
                    'grados_por_minuto', 'referencia_grados_por_minuto', 'resultado']


def categoria(codigo, texto, conexion):
    """Clasifica un renglón del CSV. Usa el código si existe; si no (archivos viejos), el texto."""
    if conexion and conexion != 'ok':
        return 'sin_conexion'
    codigo = (codigo or '').strip()
    if codigo:
        if codigo in ('corriendo', 'pausa', 'manual', 'falla'):
            return codigo
        if codigo == 'esperando':
            return 'detenida'
        if codigo == 'sin_conexion':
            return 'sin_conexion'
        return 'detenida'
    t = (texto or '').lower()
    if 'sin conexión' in t or 'offline' in t:
        return 'sin_conexion'
    if 'falla' in t or 'fault' in t:
        return 'falla'
    if 'pausa' in t or 'suspendido' in t or 'pause' in t or 'suspended' in t:
        return 'pausa'
    if 'manual' in t or 'constante' in t or 'constant' in t:
        return 'manual'
    if t.startswith('corriendo') or t.startswith('running'):
        return 'corriendo'
    return 'detenida'


def uso_de_archivo(ruta, segundos_por_renglon=60):
    """Resumen de un día a partir de su CSV."""
    minutos = {c: 0.0 for c in CATEGORIAS}
    pruebas = alarmas = renglones = 0
    anterior = None
    alarma_antes = False
    try:
        with open(ruta, newline='', encoding='utf-8-sig') as f:
            for fila in csv.DictReader(f):
                c = categoria(fila.get('estado_codigo'), fila.get('estado'), fila.get('conexion'))
                minutos[c] += segundos_por_renglon / 60.0
                renglones += 1
                if c == 'corriendo' and anterior not in ('corriendo', 'pausa', None):
                    pruebas += 1
                alarma = (fila.get('alarma') or '').strip().lower() in ('sí', 'si')
                if alarma and not alarma_antes:
                    alarmas += 1
                alarma_antes = alarma
                if c != 'sin_conexion':
                    anterior = c
    except (OSError, csv.Error, UnicodeDecodeError):
        pass
    return {'minutos': {k: round(v, 1) for k, v in minutos.items()}, 'pruebas': pruebas,
            'alarmas': alarmas, 'renglones': renglones}


def uso_por_dia(carpeta, dias=30, segundos_por_renglon=60, hoy=None):
    """Lista de días (del más viejo al más nuevo) con su uso. Guarda en caché los días ya cerrados."""
    hoy = hoy or datetime.date.today()
    ruta_cache = os.path.join(carpeta, 'uso_cache.json')
    try:
        with open(ruta_cache, encoding='utf-8') as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    cambio = False
    salida = []
    for i in range(dias - 1, -1, -1):
        dia = hoy - datetime.timedelta(days=i)
        clave = dia.strftime('%Y-%m-%d')
        ruta = os.path.join(carpeta, clave + '.csv')
        if not os.path.exists(ruta):
            salida.append({'dia': clave, 'minutos': {c: 0 for c in CATEGORIAS}, 'pruebas': 0, 'alarmas': 0,
                           'renglones': 0, 'sin_datos': True})
            continue
        tam = os.path.getsize(ruta)
        guardado = cache.get(clave)
        if dia < hoy and guardado and guardado.get('_tam') == tam:
            datos = guardado
        else:
            datos = uso_de_archivo(ruta, segundos_por_renglon)
            if dia < hoy:
                datos['_tam'] = tam
                cache[clave] = datos
                cambio = True
        d = {k: v for k, v in datos.items() if not k.startswith('_')}
        d['dia'] = clave
        d['sin_datos'] = False
        salida.append(d)
    if cambio:
        try:
            tmp = ruta_cache + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(cache, f)
            os.replace(tmp, ruta_cache)
        except OSError:
            pass
    return salida


def resumen_uso(dias_uso):
    """Totales y porcentaje de uso (corriendo + pausa) sobre el tiempo con datos."""
    total = {c: 0.0 for c in CATEGORIAS}
    pruebas = alarmas = 0
    for d in dias_uso:
        for c in CATEGORIAS:
            total[c] += d['minutos'].get(c, 0)
        pruebas += d.get('pruebas', 0)
        alarmas += d.get('alarmas', 0)
    con_datos = sum(total.values())
    ocupada = total['corriendo'] + total['pausa']
    return {'minutos': {k: round(v) for k, v in total.items()}, 'pruebas': pruebas, 'alarmas': alarmas,
            'porcentaje_uso': round(100.0 * ocupada / con_datos) if con_datos else None,
            'horas_con_datos': round(con_datos / 60.0, 1)}


class RastreadorRespuesta:
    """Mide cuánto tarda la cámara en alcanzar un setpoint nuevo."""

    SALTO_MINIMO = 5.0       # °C de cambio de setpoint para empezar a medir
    TOLERANCIA = 1.0         # °C del setpoint para darlo por alcanzado
    LIMITE_HORAS = 6         # si no llega en este tiempo, se descarta
    LENTO = 0.7              # más lento que el 70 % de su rapidez normal = lento
    MINIMO_HISTORIAL = 3     # mediciones parecidas que se necesitan para comparar

    def __init__(self, carpeta):
        self.ruta = os.path.join(carpeta, 'respuestas.csv')
        self.sp_anterior = None
        self.medicion = None

    def historial(self, ultimas=200):
        try:
            with open(self.ruta, newline='', encoding='utf-8-sig') as f:
                filas = list(csv.DictReader(f))
        except (OSError, csv.Error, UnicodeDecodeError):
            return []
        return filas[-ultimas:]

    def _referencia(self, direccion, salto):
        rapideces = []
        for fila in self.historial():
            try:
                if fila.get('direccion') != direccion:
                    continue
                s = abs(float(fila['sp_hasta']) - float(fila['sp_desde']))
                if abs(s - salto) <= 0.3 * salto:
                    rapideces.append(float(fila['grados_por_minuto']))
            except (KeyError, TypeError, ValueError):
                continue
        if len(rapideces) < self.MINIMO_HISTORIAL:
            return None
        return statistics.median(rapideces)

    def alimentar(self, lectura):
        """Recibe cada lectura. Regresa una medición terminada (diccionario) o None."""
        if lectura.get('conexion') != 'ok':
            self.medicion = None
            self.sp_anterior = None
            return None
        t, temp, sp = lectura['hora'], lectura.get('temp'), lectura.get('temp_sp')
        if temp is None or sp is None:
            return None
        terminada = None
        if self.sp_anterior is not None and abs(sp - self.sp_anterior) >= self.SALTO_MINIMO:
            self.medicion = {'inicio': t, 'sp_desde': self.sp_anterior, 'sp_hasta': sp, 'temp_inicio': temp}
        elif self.medicion and abs(sp - self.medicion['sp_hasta']) > 0.5:
            self.medicion = None                  # el setpoint volvió a cambiar: se descarta
        if self.medicion:
            m = self.medicion
            if abs(temp - m['sp_hasta']) <= self.TOLERANCIA:
                minutos = (t - m['inicio']) / 60.0
                if minutos >= 0.5:
                    salto = abs(m['sp_hasta'] - m['temp_inicio'])
                    direccion = 'calentar' if m['sp_hasta'] > m['sp_desde'] else 'enfriar'
                    rapidez = salto / minutos if minutos else 0.0
                    referencia = self._referencia(direccion, abs(m['sp_hasta'] - m['sp_desde']))
                    resultado = 'normal'
                    if referencia is None:
                        resultado = 'no reference'
                    elif rapidez < self.LENTO * referencia:
                        resultado = 'lento'
                    terminada = {
                        'inicio': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(m['inicio'])),
                        'fin': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)),
                        'direccion': direccion, 'sp_desde': round(m['sp_desde'], 1), 'sp_hasta': round(m['sp_hasta'], 1),
                        'temp_inicio': round(m['temp_inicio'], 1), 'minutos': round(minutos, 1),
                        'grados_por_minuto': round(rapidez, 2),
                        'referencia_grados_por_minuto': round(referencia, 2) if referencia else '',
                        'resultado': resultado,
                    }
                    self._guardar(terminada)
                self.medicion = None
            elif t - m['inicio'] > self.LIMITE_HORAS * 3600:
                self.medicion = None
        self.sp_anterior = sp
        return terminada

    def _guardar(self, fila):
        nueva = not os.path.exists(self.ruta)
        try:
            with open(self.ruta, 'a', newline='', encoding='utf-8-sig' if nueva else 'utf-8') as f:
                w = csv.DictWriter(f, fieldnames=CAMPOS_RESPUESTA)
                if nueva:
                    w.writeheader()
                w.writerow(fila)
        except OSError:
            pass
