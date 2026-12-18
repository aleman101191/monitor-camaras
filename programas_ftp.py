#!/usr/bin/env python3
"""
Descarga los programas (perfiles) guardados en un Smart 1.2 por FTP. SOLO LECTURA.

El manual de TPS (sección 7.4) dice que el controlador tiene FTP con la carpeta StorageCard/Programs.
Aquí solo se usan comandos de lectura: entrar, cambiar de carpeta, listar y bajar.
No existe código para subir, borrar ni renombrar archivos.

Sirve para el punto 2 (hora estimada de fin de la prueba): con un programa de ejemplo se puede leer
cuánto dura cada paso.
"""
import ftplib
import os
import re
import socket

CARPETAS = ('StorageCard/Programs', '/StorageCard/Programs', 'Programs')
NOMBRE_SEGURO = re.compile(r'[^A-Za-z0-9 ._()-]')
MAXIMO_ARCHIVOS = 200


class ErrorFTP(Exception):
    """Error al leer el FTP del controlador, con un mensaje entendible."""


def _entrar(ip, espera, usuario, clave, puerto=21):
    ftp = ftplib.FTP(timeout=espera)
    try:
        ftp.connect(ip, puerto)
    except (OSError, socket.timeout) as exc:
        raise ErrorFTP('Could not connect to the FTP of %s (%s).' % (ip, exc))
    try:
        ftp.login(usuario, clave)
    except ftplib.error_perm as exc:
        ftp.close()
        raise ErrorFTP('The FTP did not accept user "%s" (%s).' % (usuario, exc))
    except (ftplib.Error, OSError, EOFError) as exc:
        ftp.close()
        raise ErrorFTP('The FTP of %s did not answer properly when logging in (%s).' % (ip, exc or 'no answer'))
    return ftp


def bajar_programas(ip, destino, espera=15, usuario='anonymous', clave='monitor@lab', puerto=21):
    """Lista y baja los programas a la carpeta destino. Regresa (carpeta_remota, [archivos bajados])."""
    ftp = _entrar(ip, espera, usuario, clave, puerto)
    try:
        remota = None
        try:
            for carpeta in CARPETAS:
                try:
                    ftp.cwd(carpeta)
                    remota = carpeta
                    break
                except ftplib.error_perm:
                    continue
            if remota is None:
                raise ErrorFTP('I did not find the programs folder (StorageCard/Programs) on the FTP.')
            try:
                nombres = ftp.nlst()
            except ftplib.error_perm:
                nombres = []
        except (ftplib.Error, OSError, EOFError) as exc:
            raise ErrorFTP('The connection to the FTP of %s was cut (%s).' % (ip, exc or 'no answer'))
        # Todavía no sabemos en qué formato guarda la Smart 1.2 sus programas: se bajan todos los archivos
        programas = []
        for n in nombres:
            n = n.replace('\\', '/').rsplit('/', 1)[-1]
            if n and n not in ('.', '..') and n not in programas:
                programas.append(n)
        programas = programas[:MAXIMO_ARCHIVOS]
        os.makedirs(destino, exist_ok=True)
        bajados = []
        for nombre in programas:
            local = os.path.join(destino, NOMBRE_SEGURO.sub('_', nombre))
            try:
                with open(local + '.tmp', 'wb') as f:
                    ftp.retrbinary('RETR ' + nombre, f.write)
                os.replace(local + '.tmp', local)
                bajados.append(os.path.basename(local))
            except (ftplib.Error, OSError, EOFError):     # una carpeta o un archivo que no se deja bajar
                try:
                    os.remove(local + '.tmp')
                except OSError:
                    pass
        return remota, bajados
    finally:
        try:
            ftp.quit()
        except (ftplib.Error, OSError, EOFError):
            ftp.close()
