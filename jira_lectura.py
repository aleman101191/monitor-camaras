#!/usr/bin/env python3
"""
Lectura de Jira para el monitor. SOLO LECTURA.

Este archivo solo hace peticiones GET: no comenta, no cambia estados, no edita nada.
Sirve para saber, de cada cámara (EQPT):
  - qué WR abiertos tiene ligados (liga "EQPT-Used") y quién es el técnico de cada uno,
  - la fecha de la próxima calibración,
y para traer los datos de un WR cuando alguien lo anota en la fila de espera.

Funciona con un token de API de Atlassian:
  - token clásico: se usa la dirección del sitio (https://chamberlaingroup.atlassian.net)
  - token con permisos (scopes): se usa la dirección de la API de Atlassian con el cloudId
"""
import base64
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

SITIO = 'https://chamberlaingroup.atlassian.net'
CLOUD_ID = '807c33d5-2866-42f5-8db7-a2450d480fb8'
PASARELA = 'https://api.atlassian.com/ex/jira/' + CLOUD_ID

# Campos de Jira de Chamberlain (se ven en EQPT-5394 y en los WR del proyecto RM)
CAMPOS = {
    'proxima_cal': 'customfield_13204',     # EQPT: Next Cal
    'est_inicio': 'customfield_16499',      # WR: Est Start Date
    'est_fin': 'customfield_16500',         # WR: Est End Date
    'inicio_real': 'customfield_13511',     # WR: Actual Start Date
    'condiciones': 'customfield_13210',     # WR: Test Procedure Notes/Deviations
    'contacto': 'customfield_15902',        # WR: Contact
    'tipo_prueba': 'customfield_15918',     # WR: Test Type
    'sitio_prueba': 'customfield_16433',    # WR: Test Site
}
LIGA_EQPT = 'EQPT-Used'
CLAVE_VALIDA = re.compile(r'^[A-Z][A-Z0-9]{1,9}-\d{1,7}$')


class ErrorJira(Exception):
    """Error al leer Jira, con un mensaje entendible."""


def texto_plano(valor, limite=400):
    """Convierte texto de Jira (texto simple o formato ADF) en texto simple."""
    if valor is None:
        return ''
    if isinstance(valor, str):
        texto = valor
    else:
        partes = []

        def recorrer(nodo):
            if isinstance(nodo, dict):
                if nodo.get('type') == 'text' and isinstance(nodo.get('text'), str):
                    partes.append(nodo['text'])
                for hijo in nodo.get('content', []) or []:
                    recorrer(hijo)
                if nodo.get('type') in ('paragraph', 'heading', 'listItem'):
                    partes.append(' ')
            elif isinstance(nodo, list):
                for hijo in nodo:
                    recorrer(hijo)
        recorrer(valor)
        texto = ''.join(partes)
    texto = re.sub(r'[*_{}\[\]]+', '', texto)          # quita marcas de formato de Jira
    texto = re.sub(r'\s+', ' ', texto).strip()
    return texto if len(texto) <= limite else texto[:limite - 1] + '…'


def _persona(valor):
    if not isinstance(valor, dict):
        return None, None
    return valor.get('displayName'), valor.get('emailAddress')


def _opcion(valor):
    if isinstance(valor, dict):
        return valor.get('value') or valor.get('name')
    if isinstance(valor, list) and valor and isinstance(valor[0], dict):
        return ', '.join(str(v.get('value') or v.get('name') or '') for v in valor)
    return valor if isinstance(valor, str) else None


class Jira:
    """Cliente de Jira de solo lectura: el único método que habla con Jira es _get()."""

    def __init__(self, base, correo, token, espera=15):
        self.base = base.rstrip('/')
        self.espera = espera
        credencial = base64.b64encode(('%s:%s' % (correo, token)).encode('utf-8')).decode('ascii')
        self._encabezados = {'Authorization': 'Basic ' + credencial, 'Accept': 'application/json',
                             'User-Agent': 'MonitorCamaras/2.0 (solo lectura)'}

    def _get(self, ruta, params=None):
        url = self.base + ruta
        if params:
            url += '?' + urllib.parse.urlencode(params)
        pedido = urllib.request.Request(url, headers=self._encabezados, method='GET')
        try:
            with urllib.request.urlopen(pedido, timeout=self.espera) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise ErrorJira('Jira did not accept the token (401). It may be miscopied or expired.')
            if exc.code == 403:
                raise ErrorJira('The token does not have permission to see that in Jira (403).')
            if exc.code == 404:
                raise ErrorJira('Jira says it does not exist or you do not have access (404).')
            if exc.code == 429:
                raise ErrorJira('Jira asked to wait: too many queries in a row (429).')
            raise ErrorJira('Jira answered with error %d.' % exc.code)
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            razon = getattr(exc, 'reason', exc)
            raise ErrorJira('Could not reach Jira (%s). Does the Raspberry Pi have internet over Wi-Fi?' % razon)
        except (ValueError, UnicodeDecodeError):
            raise ErrorJira('Jira answered something that cannot be understood.')

    def yo(self):
        datos = self._get('/rest/api/2/myself')
        if not isinstance(datos, dict) or not datos.get('accountId'):
            raise ErrorJira('Jira did not return your account with this token.')
        return {'nombre': datos.get('displayName'), 'correo': datos.get('emailAddress')}

    def wr(self, clave):
        clave = clave.strip().upper()
        if not CLAVE_VALIDA.match(clave):
            raise ErrorJira('"%s" does not look like a Jira key (for example RM-104844).' % clave)
        campos = ['summary', 'status', 'assignee', 'duedate', 'issuetype'] + list(CAMPOS.values())
        datos = self._get('/rest/api/2/issue/' + clave, {'fields': ','.join(campos)})
        f = datos.get('fields') or {}
        tecnico, tecnico_correo = _persona(f.get('assignee'))
        contacto, contacto_correo = _persona(f.get(CAMPOS['contacto']))
        estado = f.get('status') or {}
        return {
            'clave': datos.get('key', clave),
            'titulo': f.get('summary') or '',
            'tipo': (f.get('issuetype') or {}).get('name'),
            'estado': estado.get('name'),
            'abierto': (estado.get('statusCategory') or {}).get('key') != 'done',
            'tecnico': tecnico, 'tecnico_correo': tecnico_correo,
            'contacto': contacto, 'contacto_correo': contacto_correo,
            'est_inicio': f.get(CAMPOS['est_inicio']),
            'est_fin': f.get(CAMPOS['est_fin']),
            'inicio_real': f.get(CAMPOS['inicio_real']),
            'vence': f.get('duedate'),
            'condiciones': texto_plano(f.get(CAMPOS['condiciones'])),
            'tipo_prueba': _opcion(f.get(CAMPOS['tipo_prueba'])),
            'sitio_prueba': _opcion(f.get(CAMPOS['sitio_prueba'])),
            'url': SITIO + '/browse/' + datos.get('key', clave),
        }

    def eqpt(self, clave):
        clave = clave.strip().upper()
        if not CLAVE_VALIDA.match(clave):
            raise ErrorJira('"%s" does not look like an EQPT key.' % clave)
        datos = self._get('/rest/api/2/issue/' + clave,
                          {'fields': ','.join(['summary', 'status', 'assignee', 'issuelinks', CAMPOS['proxima_cal']])})
        f = datos.get('fields') or {}
        responsable, responsable_correo = _persona(f.get('assignee'))
        abiertos = []
        for liga in f.get('issuelinks') or []:
            if ((liga.get('type') or {}).get('name')) != LIGA_EQPT:
                continue
            otro = liga.get('outwardIssue') or liga.get('inwardIssue') or {}
            estado = (otro.get('fields') or {}).get('status') or {}
            if (estado.get('statusCategory') or {}).get('key') == 'done':
                continue
            if otro.get('key'):
                abiertos.append(otro['key'])
        return {
            'clave': datos.get('key', clave),
            'estado': (f.get('status') or {}).get('name'),
            'proxima_cal': f.get(CAMPOS['proxima_cal']),
            'responsable': responsable, 'responsable_correo': responsable_correo,
            'wrs_abiertos': abiertos,
            'url': SITIO + '/browse/' + datos.get('key', clave),
        }

    def info_camara(self, eqpt, maximo_wrs=6):
        """Datos de Jira de una cámara: EQPT y sus WR abiertos con técnico y fechas."""
        e = self.eqpt(eqpt)
        wrs = []
        for clave in e['wrs_abiertos'][:maximo_wrs]:
            try:
                w = self.wr(clave)
            except ErrorJira:
                continue
            if w['abierto']:
                wrs.append(w)
        e['wrs'] = wrs
        e['hora'] = time.time()
        return e


def conectar(correo, token, base=None):
    """Prueba el token y regresa (cliente, cuenta). Si no se dice la base, prueba el sitio y luego la pasarela."""
    bases = [base] if base else [SITIO, PASARELA]
    ultimo = None
    for b in bases:
        cliente = Jira(b, correo, token)
        try:
            return cliente, cliente.yo()
        except ErrorJira as exc:
            ultimo = exc
    raise ultimo or ErrorJira('Could not connect to Jira.')


def correos_de_tecnicos(info):
    """Correos de los técnicos de los WR abiertos (o del contacto si el WR no tiene técnico)."""
    correos = []
    for w in (info or {}).get('wrs', []):
        correo = w.get('tecnico_correo') or w.get('contacto_correo')
        if correo and correo.lower() not in [c.lower() for c in correos]:
            correos.append(correo)
    return correos
