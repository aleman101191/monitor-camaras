/* Monitor de cámaras 2.1: tablero, detalle, fila de espera, planeación y ajustes; alarma de desviación,
   reportes de prueba, control de perfiles y Jira automático.
   Lo que esta página puede cambiar: la fila, los ajustes y tolerancias del monitor, pedir reportes y, solo si
   el control está prendido en la Raspberry y en la cámara, mandar órdenes de perfil con usuario, PIN y confirmación. */
(function () {
  'use strict';

  var CADA_MS = 5000;
  var ESTADOS = {
    corriendo: { texto: 'Running', clase: 'ok' },
    pausa: { texto: 'Paused', clase: 'warn' },
    manual: { texto: 'Manual mode', clase: 'info' },
    esperando: { texto: 'Waiting to start', clase: 'info' },
    terminada: { texto: 'Finished', clase: 'done' },
    detenida: { texto: 'Stopped', clase: 'idle' },
    sin_perfil: { texto: 'No profile', clase: 'idle' },
    falla: { texto: 'Fault', clase: 'bad' },
    sin_conexion: { texto: 'Offline', clase: 'bad' },
    desconocido: { texto: 'No data', clase: 'idle' }
  };
  var TIPOS = { smart12: 'TPS Smart 1.2', f4t: 'Watlow F4T', thermotron: 'Thermotron', versatenn: 'VersaTenn V' };
  var CAPACIDAD = { temperatura: 'Temperature', temperatura_humedad: 'Temperature and humidity' };
  var USO_ORDEN = ['corriendo', 'pausa', 'manual', 'falla', 'sin_conexion', 'detenida'];
  var USO_NOMBRE = { corriendo: 'Running', pausa: 'Paused', manual: 'Manual', falla: 'Fault', sin_conexion: 'Offline', detenida: 'Stopped' };
  var DIAS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  var MESES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var RUTAS = ['fila', 'planeacion', 'ajustes'];
  var ORDEN_TEXTO = { cargar: 'Load', arrancar: 'Start', pausar: 'Pause', reanudar: 'Resume', parar: 'Stop' };
  var ORDEN_AYUDA = {
    cargar: 'The chamber selects and loads the profile without starting it.',
    arrancar: 'The chamber selects, loads and starts the profile. Confirm the checklist first.',
    pausar: 'The profile holds at the current step and its timer stops.',
    reanudar: 'The profile continues from where it was paused.',
    parar: 'The profile ends. To run it again it has to be started from the beginning.'
  };
  var CANAL_ESTADO = {
    sin_datos: ['No reading yet', 'e-idle'],
    esperando: ['Waiting to reach the setpoint', 'e-idle'],
    vigilando: ['Within tolerance', 'e-ok'],
    fuera: ['Out of tolerance, no alert yet', 'e-warn'],
    desviacion: ['Deviation', 'e-bad']
  };
  var JIRA_MODO = { simulacro: 'dry run: logs what it would do, Jira does not change', real: 'writes to Jira', apagado: 'off' };

  var vista = document.getElementById('vista');
  // Company logo: shown only if the monitor has one in web/ (otherwise it stays hidden)
  (function () {
    var img = document.getElementById('logo'), enlace = document.getElementById('logoLink');
    if (!img || !enlace) { return; }
    function mostrar() { if (img.naturalWidth) { enlace.hidden = false; } }
    img.addEventListener('load', mostrar);
    if (img.complete) { mostrar(); }
  })();
  var pulso = document.getElementById('pulso');
  var pulsoTexto = document.getElementById('pulsoTexto');
  var app = { horas: leerPref('horas', 6), diasUso: leerPref('diasUso', 30), historial: null, ultimoHist: 0, ultimoArch: 0, ultimoUso: 0,
              diagAbierto: false, pidiendo: false, ultimoLento: 0 };
  var D = null;      // vista de detalle
  var FILA = null;   // vista de la fila
  var PLAN = null;   // vista de planeación
  var AJ = null;     // vista de ajustes

  // ---------------------------------------------------------------- utilidades
  function leerPref(k, d) {
    try { var v = localStorage.getItem('monitor:' + k); return v === null ? d : (isNaN(Number(v)) ? v : Number(v)); } catch (e) { return d; }
  }
  function guardarPref(k, v) { try { localStorage.setItem('monitor:' + k, String(v)); } catch (e) { /* sin almacenamiento */ } }
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function agregar(padre, hijo) {
    if (hijo === null || hijo === undefined || hijo === false) { return; }
    if (Array.isArray(hijo)) { hijo.forEach(function (h) { agregar(padre, h); }); return; }
    padre.appendChild(typeof hijo === 'string' || typeof hijo === 'number' ? document.createTextNode(String(hijo)) : hijo);
  }
  function el(tag, props) {
    var e = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        var v = props[k];
        if (v === null || v === undefined || v === false) { return; }
        if (k === 'text') { e.textContent = v; }
        else if (k === 'class') { e.className = v; }
        else if (k === 'hidden') { e.hidden = true; }
        else { e.setAttribute(k, v === true ? '' : String(v)); }
      });
    }
    for (var i = 2; i < arguments.length; i++) { agregar(e, arguments[i]); }
    return e;
  }
  function svg(tag, attrs) {
    var e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, String(attrs[k])); });
    return e;
  }
  function reemplazar(nodo, contenido) {
    while (nodo.firstChild) { nodo.removeChild(nodo.firstChild); }
    agregar(nodo, contenido);
  }
  function hay(v) { return v !== null && v !== undefined; }
  // Results the monitor keeps as internal codes (also stored in the CSV logs)
  var RESULTADOS = { hecha: 'done', rechazada: 'rejected', 'falló': 'failed', enviado: 'sent', normal: 'normal',
    lento: 'slow', 'sin referencia': 'no reference', reintento: 'retrying' };
  function textoResultado(r) { return hay(r) && RESULTADOS[r] ? RESULTADOS[r] : (r || ''); }
  function num(v, dec) { return (!hay(v) || !isFinite(v)) ? '—' : Number(v).toFixed(dec === undefined ? 1 : dec); }
  function lapso(s) {
    if (!hay(s)) { return null; }
    s = Math.max(0, Math.round(s));
    return Math.floor(s / 3600) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60);
  }
  function hace(seg) {
    seg = Math.max(0, Math.round(seg));
    if (seg < 60) { return seg + ' s ago'; }
    if (seg < 3600) { return Math.round(seg / 60) + ' min ago'; }
    if (seg < 172800) { return (seg / 3600).toFixed(1) + ' h ago'; }
    return Math.round(seg / 86400) + ' days ago';
  }
  function hora(t, conFecha) {
    var d = new Date(t * 1000);
    var h = pad(d.getHours()) + ':' + pad(d.getMinutes());
    return conFecha ? MESES[d.getMonth()] + ' ' + d.getDate() + ' ' + h : h;
  }
  function horaDia(t) {
    var d = new Date(t * 1000);
    return DIAS[d.getDay()] + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }
  function horaSeg(d) { return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()); }
  function fechaCorta(texto) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(texto || '');
    return m ? MESES[+m[2] - 1] + ' ' + (+m[3]) : (texto || '');
  }
  function fechaLarga(texto) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(texto || '');
    return m ? MESES[+m[2] - 1] + ' ' + (+m[3]) + ', ' + m[1] : (texto || '');
  }
  function diasHasta(texto) {
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(texto || '');
    if (!m) { return null; }
    var hoy = new Date(); hoy.setHours(0, 0, 0, 0);
    return Math.round((new Date(+m[1], +m[2] - 1, +m[3]) - hoy) / 86400000);
  }
  function hoyTexto() { var d = new Date(); return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }
  function kb(b) { return b < 1024 ? b + ' B' : (b / 1024).toFixed(b < 10240 ? 1 : 0) + ' KB'; }

  function pedir(url) {
    var ctrl = window.AbortController ? new AbortController() : null;
    var reloj = setTimeout(function () { if (ctrl) { ctrl.abort(); } }, 10000);
    return fetch(url, { cache: 'no-store', signal: ctrl ? ctrl.signal : undefined }).then(function (r) {
      clearTimeout(reloj);
      return r.json().then(function (j) {
        if (!r.ok) { throw new Error(j && j.error ? j.error : 'Error ' + r.status); }
        return j;
      });
    }, function (e) { clearTimeout(reloj); throw e; });
  }
  function enviar(url, datos) {
    return fetch(url, { method: 'POST', cache: 'no-store', body: JSON.stringify(datos),
      headers: { 'Content-Type': 'application/json', 'X-Monitor': '1' } }).then(function (r) {
      return r.json().then(function (j) {
        if (!r.ok) { throw new Error(j && j.error ? j.error : 'Error ' + r.status); }
        return j;
      });
    });
  }

  function marcarPulso(ok, texto) {
    pulso.className = 'pulso ' + (ok ? 'vivo' : 'caido');
    pulsoTexto.textContent = texto;
  }
  function avisoCaido() { marcarPulso(false, 'The monitor is not responding. Is the Raspberry Pi on and the program running?'); }
  function avisoVivo() { marcarPulso(true, 'Updated ' + horaSeg(new Date())); }

  function copiar(texto, boton) {
    var original = boton.textContent;
    function aviso(msg) { boton.textContent = msg; setTimeout(function () { boton.textContent = original; }, 1800); }
    function respaldo() {
      var ta = el('textarea', { readonly: true });
      ta.value = texto;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      aviso(ok ? 'Copied' : 'Could not copy');
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(texto).then(function () { aviso('Copied'); }, respaldo);
    } else {
      respaldo();
    }
  }
  function nombreUsuario() { var n = leerPref('nombre', ''); return typeof n === 'string' ? n : ''; }

  // ---------------------------------------------------------------- piezas comunes
  // Fotos: se reusa la misma imagen en cada refresco para que no parpadee ni se vuelva a bajar
  var FOTOS = {};
  function imagenFoto(url, eqpt, clase) {
    var clave = clase + '|' + url;
    if (!FOTOS[clave]) {
      FOTOS[clave] = el('img', { class: clase, src: url, alt: 'Photo of chamber ' + eqpt, loading: 'lazy', decoding: 'async' });
    }
    return FOTOS[clave];
  }

  function subtitulo(cam) {
    var partes = [];
    if (cam.nombre) { partes.push(cam.nombre); }
    if (cam.ubicacion) { partes.push(cam.ubicacion); }
    partes.push(TIPOS[cam.tipo] || cam.tipo);
    return partes.join(' · ');
  }

  function pildoras(l) {
    var cont = el('div', { class: 'pildoras' });
    if (!l) { cont.appendChild(el('span', { class: 'pildora e-idle', text: 'Reading…' })); return cont; }
    var e = ESTADOS[l.estado] || ESTADOS.desconocido;
    cont.appendChild(el('span', { class: 'pildora e-' + e.clase, text: e.texto }));
    if (l.alarma) { cont.appendChild(el('span', { class: 'pildora alarma', text: 'Alarm' })); }
    return cont;
  }

  function lectura(rotulo, v, unidad, sp, viejo, conDif) {
    var hijos = [
      el('span', { class: 'rotulo', text: rotulo }),
      el('span', { class: 'valor' }, num(v), el('small', { text: unidad })),
      el('span', { class: 'sp', text: 'Setpoint ' + num(sp) + ' ' + unidad })
    ];
    if (conDif && hay(v) && hay(sp)) {
      var d = v - sp;
      hijos.push(el('span', { class: 'dif muted', text: Math.abs(d) < 0.05 ? 'At setpoint' : (d > 0 ? '+' : '−') + Math.abs(d).toFixed(1) + ' from setpoint' }));
    }
    return el('div', { class: 'lectura' + (viejo ? ' viejo' : '') }, hijos);
  }

  function bloqueLecturas(cam, datos, grande, viejo) {
    var cont = el('div', { class: 'lecturas' + (grande ? ' grandes' : '') });
    var lt = lectura('Temperature', datos ? datos.temp : null, '°C', datos ? datos.temp_sp : null, viejo, grande);
    var tv = datos ? datos.temp : null;
    if (hay(tv)) { lt.classList.add(tv >= 30 ? 'caliente' : tv <= 5 ? 'fria' : 'templada'); }
    cont.appendChild(lt);
    var conHumedad = cam.humedad !== false && (!datos || hay(datos.hum) || hay(datos.hum_sp));
    if (conHumedad) {
      var lh = lectura('Humidity', datos ? datos.hum : null, '%RH', datos ? datos.hum_sp : null, viejo, grande);
      lh.classList.add('humedad');
      cont.appendChild(lh);
    }
    return cont;
  }

  function lineaPrograma(l) {
    if (!l || l.conexion !== 'ok') { return null; }
    var partes = [];
    if (l.perfil) { partes.push(el('b', { text: '“' + l.perfil + '”' })); }
    if (hay(l.paso)) { partes.push('Step ' + l.paso); }
    if (hay(l.restante_paso_s)) { partes.push('' + lapso(l.restante_paso_s) + ' left in step'); }
    else if (hay(l.transcurrido_paso_s)) { partes.push(lapso(l.transcurrido_paso_s) + ' into step'); }
    if (hay(l.restante_total_s)) { partes.push('' + lapso(l.restante_total_s) + ' left in profile'); }
    if (!partes.length) { return null; }
    var p = el('p', { class: 'detalle-linea' });
    partes.forEach(function (x, i) { if (i) { agregar(p, ' · '); } agregar(p, x); });
    return p;
  }

  function lineaJira(cam) {
    var j = cam.jira;
    if (!j) { return null; }
    if (!j.wrs) { return j.error ? el('p', { class: 'detalle-linea muted', text: 'Jira: ' + j.error }) : null; }
    if (!j.wrs.length) { return el('p', { class: 'detalle-linea muted', text: 'No open WR linked in Jira' }); }
    var w = j.wrs[0];
    var texto = w.clave + ' · ' + (w.tecnico || w.contacto || 'no technician') + (w.est_fin ? ' · ends approx. ' + fechaCorta(w.est_fin) : '');
    if (j.wrs.length > 1) { texto += ' · and ' + (j.wrs.length - 1) + ' more WR'; }
    return el('p', { class: 'detalle-linea muted', text: texto });
  }

  function chipCalibracion(cam) {
    var j = cam.jira;
    if (!j || !j.proxima_cal) { return null; }
    var dias = diasHasta(j.proxima_cal);
    if (dias === null || dias > 30) { return null; }
    return el('span', { class: 'chip-aviso', text: dias < 0 ? 'Calibration expired' : 'Calibration in ' + dias + ' days' });
  }

  function cajaAlarmas(l, compacta) {
    if (!l || l.conexion !== 'ok' || !l.alarmas || !l.alarmas.length) { return null; }
    var lista = compacta ? l.alarmas.slice(0, 3) : l.alarmas;
    var caja = el('div', { class: 'aviso-caja ' + (l.alarma ? 'bad' : 'warn') },
      el('strong', { text: l.alarma ? 'Alarm active' : 'Alerts on without a general alarm' }),
      el('ul', null, lista.map(function (a) { return el('li', { text: a }); })));
    if (compacta && l.alarmas.length > 3) { caja.appendChild(el('span', { text: 'and ' + (l.alarmas.length - 3) + ' more' })); }
    return caja;
  }

  function cajaConexion(cam, ahora) {
    var l = cam.lectura;
    if (!l || l.conexion === 'ok') { return null; }
    var caja = el('div', { class: 'aviso-caja bad' }, el('strong', { text: 'Offline' }), el('span', { text: l.error || '' }));
    if (cam.ultima_buena) {
      caja.appendChild(el('span', { text: 'These numbers are from the last good reading, ' + hace(ahora - cam.ultima_buena.hora) + '.' }));
    }
    return caja;
  }

  function filasDatos(filas) {
    var dl = el('dl', { class: 'datos' });
    filas.forEach(function (f) { dl.appendChild(el('dt', { text: f[0] })); dl.appendChild(el('dd', null, f[1])); });
    return dl;
  }

  function marcarMenu(ruta) {
    Array.prototype.forEach.call(document.querySelectorAll('.menu a'), function (a) {
      if (a.getAttribute('data-ruta') === ruta) { a.setAttribute('aria-current', 'page'); } else { a.removeAttribute('aria-current'); }
    });
  }
  function ponerModo(conControl) {
    var m = document.getElementById('modo');
    if (!m) { return; }
    m.textContent = conControl.length
      ? 'Profile control from the app is on for: ' + conControl.join(', ') + '. The other chambers are read only.'
      : 'Chambers are read only: this monitor does not change anything on them.';
  }
  function ponerCuentaFila(n) {
    var c = document.getElementById('cuentaFila');
    if (!c) { return; }
    c.hidden = !n;
    c.textContent = n ? String(n) : '';
  }

  // ---------------------------------------------------------------- tablero
  function chipDesviacion(cam) {
    var dv = cam.desviacion;
    if (!dv || !dv.en_desviacion) { return null; }
    var canales = Object.keys(dv.canales).filter(function (k) { return dv.canales[k].estado === 'desviacion'; });
    return el('span', { class: 'chip-aviso desv', text: 'Out of tolerance: ' + canales.map(function (k) { return k === 'temp' ? 'temperature' : 'humidity'; }).join(' and ') });
  }

  // ---------------------------------------------------------------- look of the cards (color by status)
  function tonoDe(l, sinCx, desv) {
    if (!l || sinCx) { return 'idle'; }
    if (l.alarma) { return 'bad'; }
    if (desv) { return 'warn'; }
    return (ESTADOS[l.estado] || ESTADOS.desconocido).clase;
  }
  function franja(cam, l, sinCx, ahora) {
    var izq, der = '';
    if (!l) { izq = 'Reading…'; }
    else if (sinCx) {
      izq = 'Offline';
      if (cam.ultima_buena && cam.ultima_buena.hora) { der = 'last good ' + hora(cam.ultima_buena.hora); }
    } else if (l.alarma) {
      izq = (l.alarmas && l.alarmas.length) ? l.alarmas[0] + (l.alarmas.length > 1 ? ' +' + (l.alarmas.length - 1) : '') : 'Alarm active';
    } else {
      izq = (ESTADOS[l.estado] || ESTADOS.desconocido).texto + (l.perfil ? ' · ' + l.perfil : '');
    }
    if (l && !sinCx) {
      if (l.estado === 'corriendo' && hay(l.restante_total_s)) { der = 'ends ' + horaDia(ahora + l.restante_total_s); }
      else if (hay(l.paso)) { der = 'step ' + l.paso; }
    }
    return el('div', { class: 'franja' }, el('span', { class: 'franja-estado', text: izq }), der ? el('span', { text: der }) : null);
  }
  function barraPaso(l) {
    if (!l || l.conexion !== 'ok' || !hay(l.transcurrido_paso_s) || !hay(l.restante_paso_s)) { return null; }
    var total = l.transcurrido_paso_s + l.restante_paso_s;
    if (!(total > 0)) { return null; }
    var pct = Math.max(0, Math.min(100, Math.round(100 * l.transcurrido_paso_s / total)));
    return el('div', { class: 'avance' },
      el('div', { class: 'avance-barra', role: 'progressbar', 'aria-valuenow': String(pct), 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-label': 'Step progress' },
        el('i', { style: 'width: ' + pct + '%' })),
      el('span', { text: (hay(l.paso) ? 'Step ' + l.paso + ' · ' : '') + pct + ' % · ' + lapso(l.restante_paso_s) + ' left' }));
  }
  // Mini chart of the last hour on each card (asks the monitor at most once a minute per chamber)
  var MINI = {};
  function miniGrafica(eqpt) {
    var cont = el('div', { class: 'mini', 'data-mini': eqpt });
    var c = MINI[eqpt];
    if (c && c.puntos) { pintarMini(cont, c.puntos); }
    if (!c || (!c.pidiendo && Date.now() - c.t > 60000)) { cargarMini(eqpt); }
    return cont;
  }
  function cargarMini(eqpt) {
    var c = MINI[eqpt] = MINI[eqpt] || {};
    c.pidiendo = true; c.t = Date.now();
    pedir('/api/historial/' + encodeURIComponent(eqpt) + '?horas=1').then(function (h) {
      c.puntos = h.puntos || []; c.pidiendo = false;
      var cont = document.querySelector('[data-mini="' + eqpt + '"]');
      if (cont) { pintarMini(cont, c.puntos); }
    }, function () { c.pidiendo = false; });
  }
  function pintarMini(cont, puntos) {
    var pv = puntos.filter(function (p) { return hay(p[1]); });
    if (pv.length < 2) { reemplazar(cont, null); return; }
    var valores = pv.map(function (p) { return p[1]; }).concat(pv.map(function (p) { return p[2]; }).filter(hay));
    var min = Math.min.apply(null, valores), max = Math.max.apply(null, valores);
    if (max - min < 1) { var m = (max + min) / 2; min = m - 0.5; max = m + 0.5; }
    var t0 = pv[0][0], t1 = pv[pv.length - 1][0] || t0 + 1;
    function X(t) { return (200 * (t - t0) / Math.max(1, t1 - t0)).toFixed(1); }
    function Y(v) { return (33 - 30 * (v - min) / (max - min)).toFixed(1); }
    var s = svg('svg', { viewBox: '0 0 200 36', preserveAspectRatio: 'none', 'aria-hidden': 'true' });
    var sp = pv.filter(function (p) { return hay(p[2]); });
    if (sp.length > 1) { s.appendChild(svg('polyline', { class: 'mini-sp', points: sp.map(function (p) { return X(p[0]) + ',' + Y(p[2]); }).join(' ') })); }
    s.appendChild(svg('polyline', { class: 'mini-pv', points: pv.map(function (p) { return X(p[0]) + ',' + Y(p[1]); }).join(' ') }));
    reemplazar(cont, s);
  }

  function tarjeta(cam, ahora, cada) {
    var l = cam.lectura;
    var sinCx = !!(l && l.conexion !== 'ok');
    var datos = sinCx ? cam.ultima_buena : l;
    var desv = !!(cam.desviacion && cam.desviacion.en_desviacion);
    var tono = tonoDe(l, sinCx, desv);
    var a = el('a', {
      class: 'tarjeta tono-' + tono + (l && l.alarma ? ' con-alarma' : '') + (sinCx ? ' sin-conexion' : '') + (desv && !(l && l.alarma) ? ' con-desviacion' : ''),
      href: '#' + encodeURIComponent(cam.eqpt)
    });
    a.appendChild(franja(cam, l, sinCx, ahora));
    var nombreCam = el('div', null, el('span', { class: 'eqpt', text: cam.eqpt }), el('span', { class: 'sub', text: subtitulo(cam) }));
    a.appendChild(el('div', { class: 'cab' },
      cam.foto ? el('div', { class: 'cab-id' }, imagenFoto(cam.foto, cam.eqpt, 'foto-mini'), nombreCam) : nombreCam));
    a.appendChild(bloqueLecturas(cam, datos, false, sinCx));
    if (!sinCx) { a.appendChild(miniGrafica(cam.eqpt)); }
    agregar(a, barraPaso(l));
    agregar(a, lineaPrograma(l));
    agregar(a, lineaJira(cam));
    agregar(a, cajaConexion(cam, ahora));
    agregar(a, cajaAlarmas(l, true));
    agregar(a, chipDesviacion(cam));
    var edad = l ? ahora - l.hora : 0;
    var izquierda = el('span', null, l ? 'Last reading ' + hace(edad) + (edad > 3 * cada ? ' · no new readings' : '') : 'Waiting for the first reading');
    if (hay(cam.uso_7)) { agregar(izquierda, ' · 7-day use ' + cam.uso_7 + ' %'); }
    a.appendChild(el('div', { class: 'pie-tarjeta' }, izquierda, chipCalibracion(cam), el('span', { class: 'ir', text: 'View details →' })));
    return a;
  }

  function pintarTablero(d) {
    var n = d.camaras.length, conAlarma = 0, sinCx = 0, corriendo = 0;
    d.camaras.forEach(function (c) {
      var l = c.lectura;
      if (!l) { return; }
      if (l.alarma) { conAlarma++; }
      if (l.conexion !== 'ok') { sinCx++; }
      if (l.estado === 'corriendo') { corriendo++; }
    });
    var resumen = el('div', { class: 'resumen-lab' },
      el('span', null, el('b', { text: String(n) }), n === 1 ? ' chamber' : ' chambers'),
      el('span', null, el('b', { text: String(corriendo) }), ' running'),
      el('span', null, el('b', { text: String(conAlarma) }), ' in alarm'),
      el('span', null, el('b', { text: String(sinCx) }), ' offline'),
      el('a', { href: '#fila' }, el('b', { text: String(d.fila_abiertas || 0) }), ' in the queue'));
    var grid = el('div', { class: 'tablero' });
    d.camaras.forEach(function (c) { grid.appendChild(tarjeta(c, d.ahora, d.leer_cada_segundos)); });
    if (!n) { grid.appendChild(el('p', { class: 'vacio', text: 'There are no active chambers in camaras.json.' })); }
    reemplazar(vista, [resumen, grid]);
    ponerCuentaFila(d.fila_abiertas || 0);
    document.title = (conAlarma ? '(' + conAlarma + (conAlarma === 1 ? ' alarm) ' : ' alarms) ') : '') + 'Chamber monitor';
  }

  // ---------------------------------------------------------------- detalle
  function armarDetalle(eqpt) {
    D = { eqpt: eqpt, cache: {} };
    ['cab', 'lect', 'ctrl', 'graf', 'prog', 'alarm', 'desv', 'rep', 'jira', 'uso', 'ev', 'arch', 'resp', 'diag'].forEach(function (k) {
      D[k] = el('div', { class: k === 'cab' ? 'cabecera-detalle' : 'bloque' });
    });
    D.ctrl.hidden = true;
    D.foto = el('a', { class: 'foto-detalle', target: '_blank', rel: 'noopener', title: 'Open the photo at full size', hidden: true });
    D.ficha = el('div', { class: 'ficha sin-foto' }, D.foto, el('div', { class: 'ficha-datos' }, D.cab, D.lect));
    reemplazar(vista, [
      el('a', { class: 'volver', href: '#', text: '← All chambers' }),
      D.ficha, D.ctrl, D.graf,
      el('div', { class: 'columnas' }, D.prog, D.alarm),
      el('div', { class: 'columnas' }, D.desv, D.rep),
      el('div', { class: 'columnas' }, D.jira, D.uso),
      el('div', { class: 'columnas' }, D.ev, D.arch),
      D.resp, D.diag
    ]);
    armarGraficas();
    armarUso();
    armarDiagnostico();
    armarDesviacion(eqpt);
    armarReportes(eqpt);
    reemplazar(D.cab, el('div', null, el('span', { class: 'eqpt', text: eqpt }), el('span', { class: 'sub', text: 'Loading…' })));
  }

  function siCambia(nombre, clave, pintar) {
    var texto = JSON.stringify(clave);
    if (D.cache[nombre] === texto) { return; }
    D.cache[nombre] = texto;
    pintar();
  }

  function armarGraficas() {
    var botones = el('div', { class: 'rangos', role: 'group', 'aria-label': 'Hours shown in the chart' });
    [1, 6, 24, 48].forEach(function (h) {
      var b = el('button', { type: 'button', 'aria-pressed': String(app.horas === h), text: h + ' h' });
      b.addEventListener('click', function () {
        app.horas = h;
        guardarPref('horas', h);
        Array.prototype.forEach.call(botones.children, function (x) { x.setAttribute('aria-pressed', String(x === b)); });
        cargarHistorial();
      });
      botones.appendChild(b);
    });
    D.gTemp = el('div', { class: 'grafica' });
    D.gHum = el('div', { class: 'grafica' });
    reemplazar(D.graf, [
      el('div', { class: 'bloque-cab' }, el('h3', { text: 'History' }), botones),
      el('div', { class: 'leyenda' },
        el('span', null, el('i'), 'Temperature'),
        el('span', null, el('i', { class: 'hum' }), 'Humidity'),
        el('span', null, el('i', { class: 'sp' }), 'Setpoint')),
      D.gTemp, D.gHum,
      el('p', { class: 'muted', text: 'One point is saved per minute. Gaps are periods offline or with the monitor turned off.' })
    ]);
  }

  function armarUso() {
    var botones = el('div', { class: 'rangos', role: 'group', 'aria-label': 'Days of use' });
    [7, 30, 90].forEach(function (n) {
      var b = el('button', { type: 'button', 'aria-pressed': String(app.diasUso === n), text: n + ' days' });
      b.addEventListener('click', function () {
        app.diasUso = n;
        guardarPref('diasUso', n);
        Array.prototype.forEach.call(botones.children, function (x) { x.setAttribute('aria-pressed', String(x === b)); });
        cargarUso();
      });
      botones.appendChild(b);
    });
    D.usoCifras = el('div', { class: 'cifras' });
    D.usoBarras = el('div', { class: 'barras' });
    var leyenda = el('div', { class: 'leyenda-uso' }, USO_ORDEN.map(function (c) {
      var s = svg('svg', { viewBox: '0 0 12 12', 'aria-hidden': 'true' });
      s.appendChild(svg('rect', { x: 0, y: 0, width: 12, height: 12, rx: 2, class: 'u-' + c }));
      return el('span', null, s, USO_NOMBRE[c]);
    }));
    reemplazar(D.uso, [el('div', { class: 'bloque-cab' }, el('h3', { text: 'Chamber use' }), botones), D.usoCifras, D.usoBarras, leyenda]);
  }

  function armarDiagnostico() {
    D.diagStats = el('div', { class: 'diag-in' });
    D.diagTabla = el('div', { class: 'diag-in' });
    var det = el('details', { class: 'diag' },
      el('summary', { text: 'Diagnostics: connection and raw registers' }),
      el('div', { class: 'diag-in' }, D.diagStats, D.diagTabla));
    det.open = app.diagAbierto;
    det.addEventListener('toggle', function () { app.diagAbierto = det.open; });
    reemplazar(D.diag, det);
  }

  function relojTexto(texto, horaLectura) {
    var m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(texto || '');
    if (!m) { return texto; }
    var d = new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]);
    var salida = m[3] + '/' + m[2] + '/' + m[1] + ' ' + m[4] + ':' + m[5] + ':' + m[6];
    var dif = d.getTime() / 1000 - horaLectura;
    if (Math.abs(dif) > 120) {
      salida += ' · ' + Math.round(Math.abs(dif) / 60) + ' min ' + (dif > 0 ? 'ahead' : 'behind') + ' compared with the Raspberry Pi';
    }
    return salida;
  }

  function pintarDetalle(det) {
    var ahora = det.ahora;
    var l = det.lectura;
    var sinCx = !!(l && l.conexion !== 'ok');
    var datos = sinCx ? det.ultima_buena : l;
    var c = det.config;
    document.title = det.eqpt + ' · Chamber monitor';

    reemplazar(D.cab, [
      el('div', null,
        el('span', { class: 'eqpt', text: det.eqpt }),
        el('span', { class: 'sub', text: subtitulo(det) + ' · ' + CAPACIDAD[det.capacidad] + ' · ' + det.ip + ':' + det.puerto }),
        el('span', { class: 'sub', text: l ? 'Last reading ' + hace(ahora - l.hora) : 'Waiting for the first reading' })),
      pildoras(l)
    ]);
    reemplazar(D.lect, [bloqueLecturas(det, datos, true, sinCx), cajaConexion(det, ahora)]);
    siCambia('foto', det.foto || null, function () {
      if (det.foto) {
        D.foto.setAttribute('href', det.foto);
        reemplazar(D.foto, [imagenFoto(det.foto, det.eqpt, 'foto-grande'), el('span', { class: 'foto-ver', text: 'View full photo' })]);
        D.foto.hidden = false;
        D.ficha.className = 'ficha';
      } else {
        reemplazar(D.foto, null);
        D.foto.hidden = true;
        D.ficha.className = 'ficha sin-foto';
      }
    });

    var filas = [];
    if (l && l.conexion === 'ok') {
      filas.push(['Status', l.estado_texto]);
      if (l.perfil) { filas.push(['Profile', l.perfil]); }
      if (hay(l.paso)) { filas.push(['Step', String(l.paso) + (hay(l.tipo_paso) ? ' (type ' + l.tipo_paso + ')' : '')]); }
      if (hay(l.transcurrido_paso_s)) { filas.push(['Time into step', lapso(l.transcurrido_paso_s)]); }
      if (hay(l.tiempo_30059_s)) {
        var nota = c.tiempo_30059 === 'programado' ? ' (programmed step time)'
          : c.tiempo_30059 === 'transcurrido' ? ' (elapsed time)'
            : ' (still to confirm whether it is programmed or elapsed time)';
        filas.push(['Registers 30059 to 30061', lapso(l.tiempo_30059_s) + nota]);
      }
      if (hay(l.restante_paso_s)) {
        filas.push(['Time left in step', lapso(l.restante_paso_s) + (l.estado === 'corriendo' ? ' · ends approx. ' + horaDia(ahora + l.restante_paso_s) : '')]);
      }
      if (hay(l.restante_total_s)) {
        filas.push(['Time left in profile', lapso(l.restante_total_s) + (l.estado === 'corriendo' ? ' · ends approx. ' + horaDia(ahora + l.restante_total_s) : '')]);
      }
      if (l.perfil_seleccionado) { filas.push(['Selected profile', l.perfil_seleccionado]); }
      if (l.reloj_controlador) { filas.push(['Controller clock', relojTexto(l.reloj_controlador, l.hora)]); }
      filas.push(['Controller', l.identificacion || l.tipo_texto]);
    }
    reemplazar(D.prog, [el('h3', { text: 'Program' }),
      filas.length ? filasDatos(filas) : el('p', { class: 'muted', text: 'No data: there is no connection to the chamber.' })]);

    reemplazar(D.alarm, [el('h3', { text: 'Alarms' }),
      cajaAlarmas(l, false) || el('p', { class: 'muted', text: l && l.conexion === 'ok' ? 'None.' : 'No data.' })]);

    siCambia('jira', [det.jira, det.jira_acciones], function () { pintarJira(det.jira, det.jira_acciones, det.eqpt); });
    pintarControl(det);
    pintarDesviacion(det);
    siCambia('rep', det.reportes, function () { pintarReportes(det.eqpt, det.reportes || []); });

    siCambia('ev', det.eventos, function () {
      reemplazar(D.ev, [el('h3', { text: 'Recent changes' }),
        det.eventos.length ? el('ul', { class: 'lista' }, det.eventos.map(function (e) {
          return el('li', null, el('span', { class: 'cuando', text: hora(e.hora, true) }), el('span', { text: e.texto }));
        })) : el('p', { class: 'muted', text: 'No changes recorded yet.' })]);
    });

    siCambia('resp', [det.respuestas, l ? l.programas : null], function () { pintarRespuestas(det, l); });

    var s = det.estadisticas;
    var filasDiag = [
      ['Connection', det.ip + ':' + det.puerto + ' · Unit ID ' + c.unit_id],
      ['Good readings', s.lecturas_ok + ' since ' + hora(s.desde, true)],
      ['Errors', String(s.errores) + (s.ultimo_error ? ' · the last one ' + hace(ahora - s.ultimo_error) + ': ' + s.ultimo_error_texto : '')],
      ['Word order', (c.orden_palabras === 'auto' ? 'automatic' : c.orden_palabras) + (l && l.orden_palabras ? ' · currently using ' + l.orden_palabras : '')],
      ['Rate', 'reads every ' + c.leer_cada_segundos + ' s and saves every ' + c.guardar_cada_segundos + ' s']
    ];
    var notas = (l && l.notas) || [];
    reemplazar(D.diagStats, [filasDatos(filasDiag),
      notas.length ? el('ul', { class: 'notas' }, notas.map(function (n) { return el('li', { text: n }); })) : null]);

    var registros = (l && l.diagnostico) || [];
    siCambia('tabla', registros, function () {
      if (!registros.length) {
        reemplazar(D.diagTabla, el('p', { class: 'muted', text: sinCx ? 'Offline: no new registers.' : 'No good reading yet.' }));
        return;
      }
      var boton = el('button', { class: 'boton', type: 'button', text: 'Copy table' });
      boton.addEventListener('click', function () {
        var lineas = ['Register\tValue\tHex\tMeaning\tReading'].concat(registros.map(function (r) {
          return [r.nombre, r.valor, r.hex, r.que_es, r.lectura].join('\t');
        }));
        copiar(det.eqpt + ' · ' + hora(l.hora, true) + '\n' + lineas.join('\n'), boton);
      });
      reemplazar(D.diagTabla, [
        el('div', { class: 'bloque-cab' }, el('h3', { text: 'Registers (' + registros.length + ')' }), boton),
        el('div', { class: 'tabla' }, el('table', null,
          el('thead', null, el('tr', null, ['Register', 'Value', 'Hex', 'Meaning', 'Reading'].map(function (t) { return el('th', { text: t }); }))),
          el('tbody', null, registros.map(function (r) {
            return el('tr', null, el('td', { class: 'n', text: r.nombre }), el('td', { class: 'n', text: r.valor }),
              el('td', { class: 'n', text: r.hex }), el('td', { text: r.que_es }), el('td', { class: 'n', text: r.lectura }));
          }))))
      ]);
    });
  }

  function pintarJira(j, acciones, eqpt) {
    var hijos = [el('h3', { text: 'In Jira' })];
    if (!j) {
      hijos.push(el('p', { class: 'muted', text: 'Jira is not set up. On the Raspberry Pi: python3 monitor_camaras.py --configurar' }));
    } else if (!j.wrs) {
      hijos.push(el('p', { class: 'muted', text: j.error || 'No Jira data yet.' }));
    } else {
      var dias = diasHasta(j.proxima_cal);
      var cal = j.proxima_cal ? fechaLarga(j.proxima_cal) + (dias !== null ? (dias < 0 ? ' · expired' : ' · in ' + dias + ' days') : '') : 'no date';
      hijos.push(filasDatos([
        ['EQPT', el('a', { href: j.url, target: '_blank', rel: 'noopener', text: (j.estado || '') })],
        ['Next calibration', cal],
        ['Equipment owner', j.responsable || '—']
      ]));
      if (j.wrs.length) {
        hijos.push(el('ul', { class: 'lista' }, j.wrs.map(function (w) {
          var fechas = [];
          if (w.est_inicio) { fechas.push('start ' + fechaCorta(w.est_inicio)); }
          if (w.est_fin) { fechas.push('end approx. ' + fechaCorta(w.est_fin)); }
          return el('li', null, el('a', { class: 'cuando', href: w.url, target: '_blank', rel: 'noopener', text: w.clave }),
            el('span', null, el('b', { text: w.titulo }), el('br'),
              el('span', { class: 'muted', text: (w.tecnico || w.contacto || 'no technician') + (fechas.length ? ' · ' + fechas.join(' · ') : '') + (w.estado ? ' · ' + w.estado : '') }),
              w.condiciones ? el('br') : null, w.condiciones ? el('span', { class: 'muted', text: w.condiciones }) : null));
        })));
      } else {
        hijos.push(el('p', { class: 'muted', text: 'There are no open WRs linked to this chamber.' }));
      }
      if (j.error) { hijos.push(el('p', { class: 'mensaje error', text: 'Last attempt: ' + j.error })); }
      if (j.hora) { hijos.push(el('p', { class: 'muted', text: 'Checked ' + hora(j.hora, true) + '. Refreshes every 10 minutes.' })); }
    }
    if (acciones && acciones.modo && acciones.modo !== 'apagado') {
      var vistaPrevia = el('div', { class: 'formulario' });
      var ver = el('button', { type: 'button', class: 'boton chico', text: 'Preview what it would write in Jira' });
      ver.addEventListener('click', function () {
        ver.disabled = true;
        pedir('/api/jira-vista/' + encodeURIComponent(eqpt)).then(function (r) {
          ver.disabled = false;
          reemplazar(vistaPrevia, r.acciones.length ? el('ul', { class: 'lista' }, r.acciones.map(function (a) {
            return el('li', null, el('span', { class: 'cuando', text: a.clave }),
              el('span', null, el('b', { text: a.cuando + ' · ' + a.accion }), el('br'), el('span', { class: 'muted', text: a.detalle })));
          })) : el('p', { class: 'muted', text: 'No open WRs linked: it would do nothing.' }));
        }, function (e) { ver.disabled = false; reemplazar(vistaPrevia, el('p', { class: 'mensaje error', text: e.message })); });
      });
      hijos.push(el('div', { class: 'bloque-cab' }, el('h4', { text: 'Jira automation: ' + (JIRA_MODO[acciones.modo] || acciones.modo) }), ver));
      hijos.push(vistaPrevia);
      if (acciones.recientes && acciones.recientes.length) {
        hijos.push(el('ul', { class: 'lista' }, acciones.recientes.map(function (a) {
          return el('li', null, el('span', { class: 'cuando', text: hora(a.hora, true) }),
            el('span', null, a.accion + ' ' + a.clave + ' · ', el('span', { class: 'muted', text: a.resultado })));
        })));
      } else {
        hijos.push(el('p', { class: 'muted', text: 'It has not done anything yet: it acts when each test starts and ends.' }));
      }
    }
    reemplazar(D.jira, hijos);
  }

  // ---------------------------------------------------------------- control de perfiles (propuesta C)
  function pintarControl(det) {
    var c = det.control;
    if (c && c.disponible) { ponerModo([det.eqpt]); }
    if (!c || !c.aplica) { D.ctrl.hidden = true; return; }
    D.ctrl.hidden = false;
    if (D.ctrlAbierto) { return; }                       // no se toca mientras alguien llena la confirmación
    var l = det.lectura || {};
    siCambia('ctrl', [c, l.estado, l.perfil, l.conexion], function () {
      var hijos = [el('div', { class: 'bloque-cab' }, el('h3', { text: 'Control from the app' }),
        el('span', { class: 'pildora ' + (c.disponible ? 'e-ok' : 'e-idle'), text: c.disponible ? 'On' : 'Off' }))];
      if (!c.disponible) {
        hijos.push(el('p', { class: 'muted', text: c.motivo }));
        hijos.push(el('p', { class: 'muted', text: 'When it is on, you can load, start, pause, resume and stop the profiles already saved in the chamber from here. It never changes setpoints, programs or configuration.' }));
        reemplazar(D.ctrl, hijos);
        return;
      }
      hijos.push(el('p', { class: 'detalle-linea' }, 'Loaded: ', el('b', { text: l.perfil || '—' }), ' · selected in the list: ', el('b', { text: c.escogido || '—' })));
      var botones = el('div', { class: 'acciones' });
      if (c.posibles.indexOf('arrancar') >= 0) {
        var perfil = el('select', { id: 'ctlPerfil' }, c.programas.map(function (p) { return el('option', { value: p, text: p }); }));
        if (c.escogido && c.programas.indexOf(c.escogido) >= 0) { perfil.value = c.escogido; }
        hijos.push(el('div', { class: 'campos' }, el('div', { class: 'campo' }, el('label', { for: 'ctlPerfil', text: 'Profile' }), perfil,
          el('small', { text: 'The ones saved in the chamber.' }))));
        ['cargar', 'arrancar'].forEach(function (o) {
          var b = el('button', { type: 'button', class: 'boton' + (o === 'arrancar' ? ' primario' : ''), text: ORDEN_TEXTO[o] });
          b.addEventListener('click', function () { abrirConfirmacion(det, o, perfil.value); });
          botones.appendChild(b);
        });
      } else {
        c.posibles.forEach(function (o) {
          var b = el('button', { type: 'button', class: 'boton' + (o === 'parar' ? ' peligro' : ' primario'), text: ORDEN_TEXTO[o] });
          b.addEventListener('click', function () { abrirConfirmacion(det, o, l.perfil || ''); });
          botones.appendChild(b);
        });
      }
      if (c.posibles.length) {
        hijos.push(botones);
      } else {
        hijos.push(el('p', { class: 'muted', text: l.conexion !== 'ok' ? 'No connection to the chamber: commands are not sent.' : 'With the chamber in manual mode, profile commands are not sent.' }));
      }
      D.ctrlPanel = el('div');
      hijos.push(D.ctrlPanel);
      if (c.recientes && c.recientes.length) {
        hijos.push(el('h4', { text: 'Latest commands' }));
        hijos.push(el('ul', { class: 'lista' }, c.recientes.map(function (r) {
          return el('li', null, el('span', { class: 'cuando', text: hora(r.hora, true) }),
            el('span', null, el('b', { text: (r.usuario || '—') + ' · ' + (ORDEN_TEXTO[r.orden] || r.orden) + (r.perfil ? ' «' + r.perfil + '»' : '') }),
              ' · ' + textoResultado(r.resultado), r.detalle ? el('br') : null, r.detalle ? el('span', { class: 'muted', text: r.detalle }) : null));
        })));
      }
      hijos.push(el('p', { class: 'muted', text: 'The chamber\'s own screen and stop button always take priority. Every command is logged and sends a Teams alert to the WR technician and the lab lead.' }));
      reemplazar(D.ctrl, hijos);
    });
  }

  function abrirConfirmacion(det, orden, perfil) {
    var c = det.control;
    D.ctrlAbierto = true;
    var usuario = el('select', { id: 'ctlUsuario' }, c.usuarios.map(function (u) { return el('option', { value: u.id, text: u.nombre }); }));
    var guardado = leerPref('ctlUsuario', '');
    if (guardado && c.usuarios.some(function (u) { return u.id === guardado; })) { usuario.value = guardado; }
    var pin = el('input', { type: 'password', id: 'ctlPin', inputmode: 'numeric', autocomplete: 'off' });
    var confirma = el('input', { type: 'text', id: 'ctlConfirma', autocomplete: 'off', spellcheck: 'false', placeholder: det.eqpt });
    var revision = orden === 'arrancar' ? c.revision.map(function (r) {
      var caja = el('input', { type: 'checkbox', id: 'ctlRev' + r.id });
      return { id: r.id, caja: caja, nodo: el('label', { class: 'check' }, caja, r.texto) };
    }) : [];
    var mandar = el('button', { type: 'submit', class: 'boton ' + (orden === 'parar' ? 'peligro-lleno' : 'primario'), text: 'Send the command' });
    var cancelar = el('button', { type: 'button', class: 'boton', text: 'Cancel' });
    var msg = el('p', { class: 'mensaje', role: 'status' });
    var titulo = ORDEN_TEXTO[orden] + (perfil && (orden === 'cargar' || orden === 'arrancar') ? ' «' + perfil + '»' : '') + ' on ' + det.eqpt;
    var form = el('form', { class: 'confirmar' },
      el('h4', { text: titulo }),
      el('p', { class: 'muted', text: ORDEN_AYUDA[orden] }),
      el('div', { class: 'campos' },
        el('div', { class: 'campo' }, el('label', { for: 'ctlUsuario', text: 'Sent by' }), usuario),
        el('div', { class: 'campo' }, el('label', { for: 'ctlPin', text: 'Your PIN' }), pin),
        el('div', { class: 'campo' }, el('label', { for: 'ctlConfirma', text: 'Type ' + det.eqpt + ' to confirm' }), confirma)),
      revision.length ? el('div', { class: 'revision' }, el('b', { text: 'Checklist before starting' }), revision.map(function (r) { return r.nodo; })) : null,
      el('div', { class: 'acciones' }, mandar, cancelar),
      msg);
    function cerrar() {
      D.ctrlAbierto = false;
      D.cache.ctrl = null;
      reemplazar(D.ctrlPanel, null);
      ciclo(true);
    }
    cancelar.addEventListener('click', cerrar);
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      guardarPref('ctlUsuario', usuario.value);
      mandar.disabled = true; cancelar.disabled = true;
      msg.textContent = 'Sending the command… the chamber has up to 30 seconds to confirm.'; msg.className = 'mensaje';
      var datos = { orden: orden, perfil: perfil, usuario: usuario.value, pin: pin.value, confirmacion: confirma.value, revision: {} };
      revision.forEach(function (r) { datos.revision[r.id] = r.caja.checked; });
      enviar('/api/control/' + encodeURIComponent(det.eqpt), datos).then(function (r) {
        var o = r.orden || {};
        msg.textContent = (o.resultado === 'hecha' ? 'Done. ' : 'It did not work. ') + (o.detalle || '');
        msg.className = 'mensaje ' + (o.resultado === 'hecha' ? 'ok' : 'error');
        cancelar.disabled = false; cancelar.textContent = 'Close';
        setTimeout(function () { if (D && D.ctrlAbierto) { cerrar(); } }, 6000);
      }, function (e) {
        mandar.disabled = false; cancelar.disabled = false;
        msg.textContent = e.message; msg.className = 'mensaje error';
      });
    });
    reemplazar(D.ctrlPanel, form);
    pin.focus();
  }

  // ---------------------------------------------------------------- alarma de desviación (propuesta B)
  function armarDesviacion(eqpt) {
    D.desvEstado = el('div', { class: 'formulario' });
    var t = el('input', { type: 'number', id: 'desvTemp', step: '0.1', min: '0.1', max: '50', inputmode: 'decimal' });
    var h = el('input', { type: 'number', id: 'desvHum', step: '0.5', min: '0.5', max: '50', inputmode: 'decimal' });
    var m = el('input', { type: 'number', id: 'desvMin', step: '1', min: '1', max: '240', inputmode: 'numeric' });
    var quien = el('input', { type: 'text', id: 'desvQuien', value: nombreUsuario(), autocomplete: 'name' });
    var guardar = el('button', { type: 'submit', class: 'boton primario', text: 'Use for this test' });
    D.desvQuitar = el('button', { type: 'button', class: 'boton', text: 'Go back to the chamber\'s', hidden: true });
    var msg = el('span', { class: 'mensaje', role: 'status' });
    D.desvCampos = { t: t, h: h, m: m };
    var form = el('form', { class: 'formulario' },
      el('div', { class: 'campos' },
        el('div', { class: 'campo' }, el('label', { for: 'desvTemp', text: '± °C' }), t),
        el('div', { class: 'campo' }, el('label', { for: 'desvHum', text: '± %RH' }), h),
        el('div', { class: 'campo' }, el('label', { for: 'desvMin', text: 'Minutes in a row' }), m),
        el('div', { class: 'campo' }, el('label', { for: 'desvQuien', text: 'Your name' }), quien)),
      el('div', { class: 'acciones' }, guardar, D.desvQuitar, msg),
      el('p', { class: 'muted', text: 'It is removed automatically when the test ends.' }));
    function listo(r) {
      msg.textContent = 'Done.'; msg.className = 'mensaje ok';
      guardar.disabled = false; D.desvQuitar.disabled = false;
      D.cache.desv = null;
      pintarDesviacion({ desviacion: r.desviacion, humedad: D.humedad });
    }
    function error(e) { guardar.disabled = false; D.desvQuitar.disabled = false; msg.textContent = e.message; msg.className = 'mensaje error'; }
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      guardarPref('nombre', quien.value.trim());
      guardar.disabled = true; msg.textContent = 'Saving…'; msg.className = 'mensaje';
      enviar('/api/desviacion/' + encodeURIComponent(eqpt), { temp: t.value, hum: h.value, minutos: m.value, quien: quien.value.trim() }).then(listo, error);
    });
    D.desvQuitar.addEventListener('click', function () {
      D.desvQuitar.disabled = true; msg.textContent = 'Removing…'; msg.className = 'mensaje';
      enviar('/api/desviacion/' + encodeURIComponent(eqpt), { quitar: true, quien: quien.value.trim() }).then(listo, error);
    });
    D.desvDetalles = el('details', { class: 'diag' }, el('summary', { text: 'Change the tolerance for this test' }), form);
    reemplazar(D.desv, [el('h3', { text: 'Monitor deviation alarm' }), D.desvEstado, D.desvDetalles]);
  }

  function pintarDesviacion(det) {
    var dv = det.desviacion;
    if (!dv) { D.desv.hidden = true; return; }
    D.desv.hidden = false;
    D.humedad = det.humedad;
    siCambia('desv', [dv.tolerancia, dv.canales, dv.recientes], function () {
      var tol = dv.tolerancia;
      var origen = { prueba: 'for this test' + (tol.quien ? ', set by ' + tol.quien : ''), 'cámara': 'for the chamber', 'factory default': 'factory default' }[tol.origen] || '';
      var filas = [['Tolerance', '±' + tol.temp + ' °C' + (det.humedad !== false ? ' · ±' + tol.hum + ' %RH' : '') + ' · alerts after ' + tol.minutos + ' min in a row (' + origen + ')']];
      [['temp', 'Temperature', '°C'], ['hum', 'Humidity', '%RH']].forEach(function (k) {
        if (k[0] === 'hum' && det.humedad === false) { return; }
        var ch = dv.canales[k[0]] || {};
        var e = CANAL_ESTADO[ch.estado] || CANAL_ESTADO.sin_datos;
        var extra = [];
        if (hay(ch.diferencia) && ch.estado !== 'sin_datos') { extra.push((ch.diferencia >= 0 ? '+' : '−') + Math.abs(ch.diferencia).toFixed(1) + ' ' + k[2] + ' from setpoint'); }
        if (ch.desde && (ch.estado === 'fuera' || ch.estado === 'desviacion')) { extra.push('since ' + hora(ch.desde) + ' (' + hace((det.ahora || Date.now() / 1000) - ch.desde).replace(' ago', '') + ')'); }
        if (hay(ch.max_dif) && ch.estado === 'desviacion') { extra.push('max ' + (ch.max_dif >= 0 ? '+' : '−') + Math.abs(ch.max_dif).toFixed(1)); }
        filas.push([k[1], el('span', null, el('span', { class: 'pildora ' + e[1], text: e[0] }), extra.length ? ' ' + extra.join(' · ') : '')]);
      });
      var hijos = [filasDatos(filas)];
      if (dv.recientes && dv.recientes.length) {
        hijos.push(el('ul', { class: 'lista' }, dv.recientes.map(function (r) {
          var canal = r.canal === 'temp' ? 'temperature' : 'humidity';
          var texto = r.tipo === 'inicio'
            ? (r.motivo === 'did not reach the condition' ? 'The ' + canal + ' did not reach the setpoint' : 'Deviation started on ' + canal) + ' (' + (r.max_dif >= 0 ? '+' : '−') + Math.abs(r.max_dif).toFixed(1) + ')'
            : 'Deviation ended on ' + canal + ': ' + (r.motivo || '') + (hay(r.minutos) ? ' · lasted ' + r.minutos + ' min' : '');
          return el('li', null, el('span', { class: 'cuando', text: hora(r.hora, true) }), el('span', { text: texto }));
        })));
      } else {
        hijos.push(el('p', { class: 'muted', text: 'No recent deviations. It only counts while the setpoint is steady; during ramps it waits for the reading to arrive.' }));
      }
      reemplazar(D.desvEstado, hijos);
      if (D.desvCampos && !D.desvDetalles.open) {
        D.desvCampos.t.value = tol.temp; D.desvCampos.h.value = tol.hum; D.desvCampos.m.value = tol.minutos;
      }
      D.desvQuitar.hidden = tol.origen !== 'prueba';
    });
  }

  // ---------------------------------------------------------------- reportes (propuesta A)
  function fechaHoraLocal(d) {
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  function armarReportes(eqpt) {
    D.repLista = el('div');
    var msg = el('p', { class: 'mensaje', role: 'status' });
    var ultima = el('button', { type: 'button', class: 'boton primario', text: 'Report for the last test' });
    var desde = el('input', { type: 'datetime-local', id: 'repDesde', value: fechaHoraLocal(new Date(Date.now() - 6 * 3600000)) });
    var hasta = el('input', { type: 'datetime-local', id: 'repHasta', value: fechaHoraLocal(new Date()) });
    var rango = el('button', { type: 'submit', class: 'boton', text: 'Make the report' });
    function hecho(r) {
      ultima.disabled = false; rango.disabled = false;
      var rep = r.reporte;
      reemplazar(msg, ['Done: ', el('a', { href: '/reporte/' + encodeURIComponent(eqpt) + '/' + encodeURIComponent(rep.archivos.html), target: '_blank', rel: 'noopener', text: 'open the report' })]);
      msg.className = 'mensaje ok';
      D.cache.rep = null;
      ciclo(true);
    }
    function fallo(e) { ultima.disabled = false; rango.disabled = false; msg.textContent = e.message; msg.className = 'mensaje error'; }
    ultima.addEventListener('click', function () {
      ultima.disabled = true; msg.textContent = 'Making the report…'; msg.className = 'mensaje';
      enviar('/api/reporte/' + encodeURIComponent(eqpt), { ultima: true, quien: nombreUsuario() }).then(hecho, fallo);
    });
    var form = el('form', { class: 'formulario' },
      el('div', { class: 'campos' },
        el('div', { class: 'campo' }, el('label', { for: 'repDesde', text: 'From' }), desde),
        el('div', { class: 'campo' }, el('label', { for: 'repHasta', text: 'To' }), hasta)),
      el('div', { class: 'acciones' }, rango));
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      rango.disabled = true; msg.textContent = 'Making the report…'; msg.className = 'mensaje';
      enviar('/api/reporte/' + encodeURIComponent(eqpt), { desde: desde.value, hasta: hasta.value, quien: nombreUsuario() }).then(hecho, fallo);
    });
    reemplazar(D.rep, [el('h3', { text: 'Test reports' }),
      el('p', { class: 'muted', text: 'They are made automatically when each test ends: a page with charts, a PDF and a CSV.' }),
      el('div', { class: 'acciones' }, ultima), msg,
      el('details', { class: 'diag' }, el('summary', { text: 'Report for a time range' }), form),
      D.repLista]);
  }

  function pintarReportes(eqpt, lista) {
    if (!lista.length) { reemplazar(D.repLista, el('p', { class: 'muted', text: 'No reports for this chamber yet.' })); return; }
    var base = '/reporte/' + encodeURIComponent(eqpt) + '/';
    reemplazar(D.repLista, el('ul', { class: 'lista reportes' }, lista.map(function (r) {
      var s = r.resumen || {};
      var partes = [lapso(r.fin - r.inicio).replace(/:\d\d$/, ' h')];
      if (hay(s.minutos_fuera_temp)) { partes.push(s.minutos_fuera_temp + ' min out of tolerance'); }
      if (s.desviaciones) { partes.push(s.desviaciones + (s.desviaciones === 1 ? ' deviation' : ' deviations')); }
      if (s.alarmas) { partes.push(s.alarmas + (s.alarmas === 1 ? ' alarm' : ' alarms')); }
      return el('li', null, el('span', { class: 'cuando', text: hora(r.inicio, true) }),
        el('span', null, el('b', { text: r.perfil || 'Test' }), ' · ' + partes.join(' · '), el('br'),
          el('span', { class: 'muted', text: r.motivo || '' }), el('br'),
          el('a', { href: base + encodeURIComponent(r.archivos.html), target: '_blank', rel: 'noopener', text: 'View' }), ' · ',
          el('a', { href: base + encodeURIComponent(r.archivos.pdf), target: '_blank', rel: 'noopener', text: 'PDF' }), ' · ',
          el('a', { href: base + encodeURIComponent(r.archivos.csv), text: 'CSV' })));
    })));
  }

  function pintarRespuestas(det, l) {
    var hijos = [el('h3', { text: 'Programs and response times' })];
    var progs = (l && l.programas) || [];
    hijos.push(el('p', { class: 'muted', text: progs.length ? 'First programs saved in the chamber: ' + progs.join(' · ') : 'The chamber does not report its list of programs.' }));
    var r = det.respuestas || [];
    if (r.length) {
      hijos.push(el('div', { class: 'tabla' }, el('table', null,
        el('thead', null, el('tr', null, ['When', 'Change', 'Took', 'Rate', 'Result'].map(function (t) { return el('th', { text: t }); }))),
        el('tbody', null, r.map(function (x) {
          return el('tr', null, el('td', { class: 'n', text: (x.inicio || '').slice(5, 16) }),
            el('td', { text: (x.direccion === 'enfriar' ? 'Cool ' : 'Heat ') + x.sp_desde + ' → ' + x.sp_hasta + ' °C' }),
            el('td', { class: 'n', text: x.minutos + ' min' }),
            el('td', { class: 'n', text: x.grados_por_minuto + ' °C/min' + (x.referencia_grados_por_minuto ? ' (normal ' + x.referencia_grados_por_minuto + ')' : '') }),
            el('td', { text: textoResultado(x.resultado) }));
        })))));
    } else {
      hijos.push(el('p', { class: 'muted', text: 'No measurements yet. One is taken every time the setpoint jumps 5 °C or more.' }));
    }
    reemplazar(D.resp, hijos);
  }

  function pintarArchivos(eqpt, archivos) {
    siCambia('arch', archivos, function () {
      var items = archivos.map(function (a) {
        var nombre = a.nombre === 'eventos.csv' ? 'Status changes' : a.nombre === 'respuestas.csv' ? 'Response times' : a.nombre.replace('.csv', '');
        return el('li', null,
          el('span', null, nombre, el('span', { class: 'muted', text: ' · ' + kb(a.bytes) })),
          el('a', { href: '/descargar/' + encodeURIComponent(eqpt) + '/' + encodeURIComponent(a.nombre), download: eqpt + '_' + a.nombre, text: 'Download' }));
      });
      reemplazar(D.arch, [el('h3', { text: 'CSV history' }),
        el('p', { class: 'muted', text: 'One file per day, one line per minute. Opens in Excel.' }),
        items.length ? el('ul', { class: 'lista archivos' }, items) : el('p', { class: 'muted', text: 'No files yet.' })]);
    });
  }

  // ---------------------------------------------------------------- gráficas
  function escala(min, max, n) {
    var bruto = (max - min) / n;
    var paso = Math.pow(10, Math.floor(Math.log(bruto) / Math.LN10));
    var r = bruto / paso;
    if (r >= 7.5) { paso *= 10; } else if (r >= 3.5) { paso *= 5; } else if (r >= 1.5) { paso *= 2; }
    var a = Math.floor(min / paso) * paso, b = Math.ceil(max / paso) * paso;
    var valores = [];
    for (var v = a; v <= b + paso / 2; v += paso) { valores.push(Math.round(v / paso) * paso); }
    return { min: a, max: b, paso: paso, valores: valores };
  }
  function decimales(paso) { return paso >= 1 ? 0 : paso >= 0.1 ? 1 : 2; }

  function grafica(cont, puntos, o) {
    reemplazar(cont, el('div', { class: 'muted', text: o.nombre + ' (' + o.unidad + ')' }));
    var vals = [];
    puntos.forEach(function (p) { if (hay(p[1])) { vals.push(p[1]); } if (hay(p[2])) { vals.push(p[2]); } });
    if (!vals.length) {
      cont.appendChild(el('p', { class: 'vacio', text: 'No data in this range yet. One point is saved per minute.' }));
      return;
    }
    var ancho = Math.max(300, Math.round(cont.clientWidth || 640)), alto = 200;
    var m = { i: 46, d: 58, a: 10, b: 24 };
    var min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
    if (max - min < 1) { var centro = (max + min) / 2; min = centro - 0.5; max = centro + 0.5; }
    var e = escala(min, max, 4);
    var dec = decimales(e.paso);
    function X(t) { return m.i + (t - o.desde) / (o.hasta - o.desde) * (ancho - m.i - m.d); }
    function Y(v) { return m.a + (e.max - v) / (e.max - e.min) * (alto - m.a - m.b); }
    var s = svg('svg', { viewBox: '0 0 ' + ancho + ' ' + alto, role: 'img',
      'aria-label': o.nombre + ' for the last ' + o.horas + ' h, between ' + num(Math.min.apply(null, vals)) + ' and ' + num(Math.max.apply(null, vals)) + ' ' + o.unidad });
    e.valores.forEach(function (v) {
      var y = Y(v);
      s.appendChild(svg('line', { class: 'rejilla', x1: m.i, x2: ancho - m.d, y1: y, y2: y }));
      var t = svg('text', { class: 'eje', x: m.i - 6, y: y + 4, 'text-anchor': 'end' });
      t.textContent = v.toFixed(dec);
      s.appendChild(t);
    });
    var rango = o.hasta - o.desde;
    var pasoX = rango <= 3700 ? 900 : rango <= 6 * 3700 ? 3600 : rango <= 24 * 3700 ? 4 * 3600 : 8 * 3600;
    var desfase = new Date().getTimezoneOffset() * 60;
    for (var tx = Math.ceil((o.desde - desfase) / pasoX) * pasoX + desfase; tx <= o.hasta; tx += pasoX) {
      var x = X(tx);
      s.appendChild(svg('line', { class: 'rejilla', x1: x, x2: x, y1: m.a, y2: alto - m.b, 'stroke-dasharray': '2 4' }));
      var etq = svg('text', { class: 'eje', x: x, y: alto - 6, 'text-anchor': 'middle' });
      etq.textContent = hora(tx);
      s.appendChild(etq);
    }
    function trazo(idx) {
      var d = '', antes = null;
      puntos.forEach(function (p) {
        var v = p[idx];
        if (!hay(v)) { antes = null; return; }
        var xy = X(p[0]).toFixed(1) + ' ' + Y(v).toFixed(1);
        if (antes === null || p[0] - antes > 180) { d += 'M' + xy + ' L' + xy + ' '; } else { d += 'L' + xy + ' '; }
        antes = p[0];
      });
      return d;
    }
    var dsp = trazo(2);
    if (dsp) { s.appendChild(svg('path', { class: 'sp', d: dsp })); }
    var dpv = trazo(1);
    if (dpv) { s.appendChild(svg('path', { class: 'pv ' + o.clase, d: dpv })); }
    for (var i = puntos.length - 1; i >= 0; i--) {
      if (hay(puntos[i][1])) {
        var px = X(puntos[i][0]), py = Y(puntos[i][1]);
        s.appendChild(svg('circle', { class: 'punto-final ' + o.clase, cx: px.toFixed(1), cy: py.toFixed(1), r: 4 }));
        var final = svg('text', { class: 'etiqueta-final', x: (px + 8).toFixed(1), y: (py + 4).toFixed(1) });
        final.textContent = num(puntos[i][1]);
        s.appendChild(final);
        break;
      }
    }
    cont.appendChild(s);
  }

  function pintarGraficas() {
    if (!D || !app.historial) { return; }
    var h = app.historial;
    var o = { desde: h.ahora - h.horas * 3600, hasta: h.ahora, horas: h.horas };
    var temp = h.puntos.map(function (p) { return [p[0], p[1], p[2]]; });
    var hum = h.puntos.map(function (p) { return [p[0], p[3], p[4]]; });
    grafica(D.gTemp, temp, { desde: o.desde, hasta: o.hasta, horas: o.horas, unidad: '°C', clase: '', nombre: 'Temperature' });
    var conHumedad = hum.some(function (p) { return hay(p[1]) || hay(p[2]); });
    D.gHum.hidden = !conHumedad;
    if (conHumedad) {
      grafica(D.gHum, hum, { desde: o.desde, hasta: o.hasta, horas: o.horas, unidad: '%RH', clase: 'hum', nombre: 'Humidity' });
    }
  }

  function barrasUso(cont, dias) {
    var ancho = Math.max(300, Math.round(cont.clientWidth || 600)), alto = 150;
    var m = { i: 30, d: 6, a: 8, b: 20 };
    var n = dias.length || 1;
    var paso = (ancho - m.i - m.d) / n;
    var barra = Math.max(2, paso * 0.72);
    function Y(min) { return m.a + (1 - min / 1440) * (alto - m.a - m.b); }
    var s = svg('svg', { viewBox: '0 0 ' + ancho + ' ' + alto, role: 'img', 'aria-label': 'Hours per status each day' });
    [0, 12, 24].forEach(function (h) {
      var y = Y(h * 60);
      s.appendChild(svg('line', { class: 'rejilla', x1: m.i, x2: ancho - m.d, y1: y, y2: y }));
      var t = svg('text', { class: 'eje', x: m.i - 4, y: y + 3, 'text-anchor': 'end' });
      t.textContent = h + ' h';
      s.appendChild(t);
    });
    var cada = n <= 7 ? 1 : n <= 31 ? 5 : 15;
    dias.forEach(function (d, i) {
      var x = m.i + i * paso + (paso - barra) / 2;
      if (d.sin_datos) {
        s.appendChild(svg('rect', { class: 'u-vacio', x: x.toFixed(1), y: Y(1440).toFixed(1), width: barra.toFixed(1), height: (Y(0) - Y(1440)).toFixed(1) }));
      } else {
        var acumulado = 0;
        USO_ORDEN.forEach(function (cat) {
          var min = d.minutos[cat] || 0;
          if (min <= 0) { return; }
          var y1 = Y(Math.min(1440, acumulado + min)), y0 = Y(Math.min(1440, acumulado));
          var r = svg('rect', { class: 'u-' + cat, x: x.toFixed(1), y: y1.toFixed(1), width: barra.toFixed(1), height: Math.max(0.5, y0 - y1).toFixed(1) });
          var tt = svg('title');
          tt.textContent = fechaCorta(d.dia) + ': ' + USO_NOMBRE[cat] + ' ' + (min / 60).toFixed(1) + ' h';
          r.appendChild(tt);
          s.appendChild(r);
          acumulado += min;
        });
      }
      if (i % cada === 0 || i === n - 1) {
        var t = svg('text', { class: 'eje', x: (x + barra / 2).toFixed(1), y: alto - 6, 'text-anchor': 'middle' });
        t.textContent = fechaCorta(d.dia);
        s.appendChild(t);
      }
    });
    reemplazar(cont, s);
  }

  function pintarUso(datos) {
    if (!D) { return; }
    var r = datos.resumen;
    reemplazar(D.usoCifras, [
      el('div', { class: 'cifra' }, el('b', { text: hay(r.porcentaje_uso) ? r.porcentaje_uso + ' %' : '—' }), el('span', { text: 'of the time running a test' })),
      el('div', { class: 'cifra' }, el('b', { text: String(r.pruebas) }), el('span', { text: r.pruebas === 1 ? 'test started' : 'tests started' })),
      el('div', { class: 'cifra' }, el('b', { text: String(r.alarmas) }), el('span', { text: 'times in alarm' })),
      el('div', { class: 'cifra' }, el('b', { text: (r.minutos.sin_conexion / 60).toFixed(1) + ' h' }), el('span', { text: 'offline' }))
    ]);
    barrasUso(D.usoBarras, datos.dias);
    D.ultimosDiasUso = datos.dias;
  }

  // ---------------------------------------------------------------- fila de espera
  function armarFila() {
    FILA = { lista: el('div'), cerradas: el('div'), mensaje: el('p', { class: 'mensaje', role: 'status' }),
             previa: el('div', { class: 'vista-previa', hidden: true }), datos: null, selectsListos: false };
    var f = FILA;
    f.wr = el('input', { type: 'text', id: 'filaWr', placeholder: 'RM-104844', autocomplete: 'off', spellcheck: 'false' });
    f.tipo = el('select', { id: 'filaTipo' });
    Object.keys(CAPACIDAD).forEach(function (k) { f.tipo.appendChild(el('option', { value: k, text: CAPACIDAD[k] })); });
    f.camara = el('select', { id: 'filaCamara' }, el('option', { value: '', text: 'Any compatible chamber' }));
    f.desde = el('input', { type: 'date', id: 'filaDesde', value: hoyTexto() });
    f.nombre = el('input', { type: 'text', id: 'filaNombre', placeholder: 'Your name', autocomplete: 'name', value: nombreUsuario() });
    f.correo = el('input', { type: 'email', id: 'filaCorreo', placeholder: 'To alert you on Teams', autocomplete: 'email' });
    f.notas = el('textarea', { id: 'filaNotas', rows: 2, placeholder: 'For example: I need −40 °C, or the large chamber' });
    var buscar = el('button', { type: 'button', class: 'boton', text: 'Look up in Jira' });
    var agregarBtn = el('button', { type: 'submit', class: 'boton primario', text: 'Add to the queue' });
    f.nombre.addEventListener('change', function () { guardarPref('nombre', f.nombre.value.trim()); });
    buscar.addEventListener('click', buscarWr);
    f.wr.addEventListener('change', buscarWr);
    var formulario = el('form', { class: 'formulario' },
      el('div', { class: 'campos' },
        el('div', { class: 'campo' }, el('label', { for: 'filaWr', text: 'Jira WR' }), f.wr, el('small', { text: 'The monitor pulls the title, technician and dates from Jira.' })),
        el('div', { class: 'campo' }, el('label', { for: 'filaTipo', text: 'Chamber type' }), f.tipo),
        el('div', { class: 'campo' }, el('label', { for: 'filaCamara', text: 'Preferred chamber' }), f.camara),
        el('div', { class: 'campo' }, el('label', { for: 'filaDesde', text: 'I need it from' }), f.desde),
        el('div', { class: 'campo' }, el('label', { for: 'filaNombre', text: 'Your name' }), f.nombre),
        el('div', { class: 'campo' }, el('label', { for: 'filaCorreo', text: 'Email for the alert' }), f.correo, el('small', { text: 'If you leave it empty, the WR technician\'s email is used.' })),
        el('div', { class: 'campo ancho' }, el('label', { for: 'filaNotas', text: 'Notes' }), f.notas)),
      f.previa,
      el('div', { class: 'acciones' }, buscar, agregarBtn, f.mensaje));
    formulario.addEventListener('submit', function (ev) {
      ev.preventDefault();
      guardarPref('nombre', f.nombre.value.trim());
      agregarBtn.disabled = true;
      ponerMensaje('Adding…', '');
      enviar('/api/fila', { wr: f.wr.value, tipo: f.tipo.value, camara: f.camara.value, desde: f.desde.value,
        quien: f.nombre.value, correo: f.correo.value, notas: f.notas.value }).then(function (r) {
        agregarBtn.disabled = false;
        ponerMensaje('Done: ' + r.solicitud.wr + ' was added to the queue.', 'ok');
        f.wr.value = ''; f.correo.value = ''; f.notas.value = ''; f.previa.hidden = true;
        cargarFila();
      }, function (e) { agregarBtn.disabled = false; ponerMensaje(e.message, 'error'); });
    });
    reemplazar(vista, [
      el('div', { class: 'bloque' }, el('h3', { text: 'Request a chamber' }),
        el('p', { class: 'muted', text: 'Enter your WR and the chamber type. When a test ends on a compatible chamber, the monitor alerts the first person in the queue and the lab lead on Teams.' }),
        formulario),
      el('div', { class: 'bloque' }, el('h3', { text: 'Waiting queue' }), f.lista),
      el('div', { class: 'bloque' }, el('details', null, el('summary', { text: 'Closed in the last two weeks' }), f.cerradas))
    ]);
    document.title = 'Queue · Chamber monitor';
  }

  function ponerMensaje(texto, clase) {
    FILA.mensaje.textContent = texto;
    FILA.mensaje.className = 'mensaje' + (clase ? ' ' + clase : '');
  }

  function buscarWr() {
    var f = FILA;
    var clave = f.wr.value.trim().toUpperCase();
    if (!clave) { return; }
    f.wr.value = clave;
    ponerMensaje('Looking up ' + clave + ' in Jira…', '');
    pedir('/api/jira/wr/' + encodeURIComponent(clave)).then(function (w) {
      ponerMensaje('', '');
      reemplazar(f.previa, [el('b', { text: w.clave + ' · ' + w.titulo }),
        el('span', { class: 'muted', text: 'Technician: ' + (w.tecnico || w.contacto || 'no technician') + (w.estado ? ' · ' + w.estado : '') +
          (w.est_inicio ? ' · start ' + fechaCorta(w.est_inicio) : '') + (w.est_fin ? ' · end ' + fechaCorta(w.est_fin) : '') }),
        w.condiciones ? el('span', { class: 'muted', text: w.condiciones }) : null]);
      f.previa.hidden = false;
      if (!f.correo.value && (w.tecnico_correo || w.contacto_correo)) { f.correo.value = w.tecnico_correo || w.contacto_correo; }
      if (w.est_inicio && f.desde.value === hoyTexto() && w.est_inicio > hoyTexto()) { f.desde.value = w.est_inicio; }
      if (/humid|humedad|%\s*rh|hr\b/i.test((w.titulo || '') + ' ' + (w.condiciones || ''))) { f.tipo.value = 'temperatura_humedad'; }
    }, function (e) {
      f.previa.hidden = true;
      ponerMensaje(e.message + ' You can still add it; it will be saved without the Jira data.', 'error');
    });
  }

  function accionFila(s, tipo) {
    var quien = (FILA.nombre.value || nombreUsuario()).trim();
    if (!quien) { ponerMensaje('Enter your name above before changing the queue.', 'error'); FILA.nombre.focus(); return; }
    var p;
    if (tipo === 'arriba' || tipo === 'abajo') {
      p = enviar('/api/fila/' + s.id + '/mover', { direccion: tipo, quien: quien });
    } else if (tipo === 'asignado') {
      var camara = window.prompt('Which chamber did ' + s.wr + ' get? (for example EQPT-5394)', s.avisado_por || s.camara || '');
      if (camara === null) { return; }
      p = enviar('/api/fila/' + s.id + '/estado', { estado: 'asignado', quien: quien, camara: camara.trim() });
    } else if (tipo === 'cancelado') {
      if (!window.confirm('Remove ' + s.wr + ' from the queue?')) { return; }
      p = enviar('/api/fila/' + s.id + '/estado', { estado: 'cancelado', quien: quien });
    } else {
      p = enviar('/api/fila/' + s.id + '/estado', { estado: 'espera', quien: quien });
    }
    p.then(function () { ponerMensaje('Change saved.', 'ok'); cargarFila(); }, function (e) { ponerMensaje(e.message, 'error'); });
  }

  function itemFila(s, pos, abierta) {
    var meta = [CAPACIDAD[s.tipo] || s.tipo, 'from ' + fechaCorta(s.desde), s.tecnico || s.creado_por];
    if (s.camara) { meta.push('prefers ' + s.camara); }
    if (s.est_fin) { meta.push('WR ends approx. ' + fechaCorta(s.est_fin)); }
    var botones = el('div', { class: 'botones-fila' });
    function boton(texto, tipo, clase) {
      var b = el('button', { type: 'button', class: 'boton chico' + (clase ? ' ' + clase : ''), text: texto });
      b.addEventListener('click', function () { accionFila(s, tipo); });
      botones.appendChild(b);
    }
    if (abierta) {
      boton('↑', 'arriba');
      boton('↓', 'abajo');
      if (s.estado === 'avisado') { boton('Back to the queue', 'espera'); }
      boton('Has a chamber', 'asignado');
      boton('Cancel', 'cancelado', 'peligro');
    }
    var estado = s.estado === 'avisado' ? 'Notified: a chamber became available, ' + (s.avisado_por || 'chamber') :
      s.estado === 'asignado' ? 'Has a chamber' + (s.camara_asignada ? ': ' + s.camara_asignada : '') :
        s.estado === 'cancelado' ? 'Cancelled' : '';
    return el('li', { class: 'solicitud' + (s.estado === 'avisado' ? ' notified' : '') },
      el('span', { class: 'pos', text: abierta ? String(pos) : '·' }),
      el('div', { class: 'que' },
        el('span', null, s.wr_url ? el('a', { href: s.wr_url, target: '_blank', rel: 'noopener', text: s.wr }) : s.wr, ' ', el('b', { text: s.wr_titulo || '' })),
        el('span', { class: 'meta', text: meta.join(' · ') }),
        s.notas ? el('span', { class: 'meta', text: 'Notes: ' + s.notas }) : null,
        estado ? el('span', { class: 'meta', text: estado }) : null,
        el('span', { class: 'meta', text: 'Requested by ' + s.creado_por + ' on ' + hora(s.creado, true) })),
      botones);
  }

  function pintarFila(d) {
    var f = FILA;
    if (!f.selectsListos) {
      d.camaras.forEach(function (c) { f.camara.appendChild(el('option', { value: c.eqpt, text: c.eqpt + (c.nombre ? ' · ' + c.nombre : '') })); });
      f.selectsListos = true;
    }
    var abiertas = d.solicitudes.filter(function (s) { return s.estado === 'espera' || s.estado === 'avisado'; });
    var cerradas = d.solicitudes.filter(function (s) { return s.estado === 'asignado' || s.estado === 'cancelado'; });
    var clave = JSON.stringify(d.solicitudes);
    if (f.ultimaClave === clave) { return; }
    f.ultimaClave = clave;
    reemplazar(f.lista, abiertas.length ? el('ol', { class: 'solicitudes' }, abiertas.map(function (s, i) { return itemFila(s, i + 1, true); }))
      : el('p', { class: 'muted', text: 'Nobody is in the queue.' }));
    reemplazar(f.cerradas, cerradas.length ? el('ul', { class: 'solicitudes' }, cerradas.map(function (s) { return itemFila(s, 0, false); }))
      : el('p', { class: 'muted', text: 'None.' }));
    ponerCuentaFila(abiertas.length);
    if (!d.jira) { ponerMensaje('Jira is not set up: requests are saved without the WR data.', ''); }
  }

  // ---------------------------------------------------------------- planeación
  function armarPlan() {
    PLAN = { cont: el('div', { class: 'bloque' }), fila: el('div', { class: 'bloque' }) };
    reemplazar(vista, [
      el('div', { class: 'bloque' }, el('h3', { text: 'Weekly plan' }),
        el('p', { class: 'muted', text: 'Status of each chamber, its open WRs in Jira with the estimated end date, and who is next in the queue. On Mondays at 7:30 the monitor sends this summary to the lab lead on Teams.' })),
      PLAN.cont, PLAN.fila]);
    document.title = 'Plan · Chamber monitor';
  }

  function pintarPlan(d) {
    var filas = d.camaras.map(function (c) {
      var l = c.lectura;
      var e = l ? (ESTADOS[l.estado] || ESTADOS.desconocido) : ESTADOS.desconocido;
      var wrs = (c.jira && c.jira.wrs) || [];
      var cal = c.jira && c.jira.proxima_cal ? fechaLarga(c.jira.proxima_cal) : '—';
      return el('tr', null,
        el('td', null, el('a', { href: '#' + encodeURIComponent(c.eqpt), text: c.eqpt }), el('br'), el('span', { class: 'chico', text: CAPACIDAD[c.capacidad] })),
        el('td', null, el('span', { class: 'pildora e-' + e.clase, text: e.texto }), l && l.alarma ? el('span', { class: 'pildora alarma', text: 'Alarm' }) : null,
          l && l.perfil ? el('div', { class: 'chico', text: '“' + l.perfil + '”' }) : null),
        el('td', null, wrs.length ? wrs.map(function (w) {
          return el('div', null, el('a', { href: w.url, target: '_blank', rel: 'noopener', text: w.clave }), ' ',
            el('span', { class: 'chico', text: (w.tecnico || 'no technician') + (w.est_fin ? ' · ends approx. ' + fechaCorta(w.est_fin) : '') }));
        }) : el('span', { class: 'chico', text: c.jira && c.jira.wrs ? 'No open WR' : 'No Jira data' })),
        el('td', null, c.siguiente ? [c.siguiente.wr, el('br'), el('span', { class: 'chico', text: c.siguiente.tecnico || c.siguiente.creado_por })] : el('span', { class: 'chico', text: '—' })),
        el('td', { class: 'n', text: hay(c.uso_semana.porcentaje_uso) ? c.uso_semana.porcentaje_uso + ' %' : '—' }),
        el('td', { class: 'n', text: cal }));
    });
    reemplazar(PLAN.cont, el('div', { class: 'plan' }, el('table', null,
      el('thead', null, el('tr', null, ['Chamber', 'Status', 'WR in Jira', 'Next in queue', '7-day use', 'Calibration'].map(function (t) { return el('th', { text: t }); }))),
      el('tbody', null, filas))));
    var abiertas = d.fila || [];
    reemplazar(PLAN.fila, [el('div', { class: 'bloque-cab' }, el('h3', { text: 'Waiting queue (' + abiertas.length + ')' }), el('a', { href: '#fila', text: 'Open the queue →' })),
      abiertas.length ? el('ol', { class: 'notas' }, abiertas.map(function (s) {
        return el('li', { text: s.wr + ' · ' + (s.wr_titulo || '') + ' · ' + (CAPACIDAD[s.tipo] || s.tipo) + ' · from ' + fechaCorta(s.desde) + ' · ' + (s.tecnico || s.creado_por) + (s.estado === 'avisado' ? ' · already notified' : '') });
      })) : el('p', { class: 'muted', text: 'Nobody is in the queue.' })]);
    ponerCuentaFila(abiertas.length);
  }

  // ---------------------------------------------------------------- ajustes
  function armarAjustes() {
    AJ = { estado: el('div', { class: 'bloque' }), prueba: el('div', { class: 'bloque' }), camaras: el('div', { class: 'bloque' }), lista: null, cargado: false };
    reemplazar(vista, [AJ.estado, AJ.prueba, AJ.camaras]);
    document.title = 'Settings · Chamber monitor';
  }

  function pintarEstadoAjustes(d) {
    var t = d.teams, j = d.jira;
    reemplazar(AJ.estado, [el('h3', { text: 'Connections' }), filasDatos([
      ['Jira', j.configurado ? 'Queries as ' + j.cuenta + (j.error ? ' · last error: ' + j.error : ' · working') : 'Not set up'],
      ['Teams', !t.configurado ? 'Not set up'
        : t.modo_prueba ? 'Test mode: every alert goes only to ' + t.responsable + ', with a note saying who would get it. Turn it off with --configurar.'
        : 'Alerts active to ' + (t.encargado || 'no lab lead') + ' and to the WR technician · daily check-in at ' + (t.responsable || 'nobody')],
      ['Pending alerts', String(t.pendientes || 0)],
      ['SharePoint backup', d.respaldo ? 'On, every night' : 'Off'],
      ['Kept', d.conservar_meses ? d.conservar_meses + ' months of history' : 'All history'],
      ['Settings PIN', d.pin ? 'Set' : 'No PIN: set it with --configurar'],
      ['Profile control', !d.control ? '—' : !d.control.activo ? 'Off on the Raspberry Pi (turn it on with --configurar)'
        : 'On at the Raspberry Pi · chambers: ' + (d.control.camaras.length ? d.control.camaras.join(', ') : 'none yet')
          + ' · users: ' + (d.control.usuarios.length ? d.control.usuarios.join(', ') : 'nobody (add them with --usuarios)')],
      ['Jira automation', JIRA_MODO[d.jira_escritura] || '—'],
      ['Reports', 'Made automatically when each test ends' + (d.reportes && d.reportes.sharepoint ? ' · copied to SharePoint' : '')
        + (d.reportes && d.reportes.carpeta ? ' · folder button in the alerts' : '')],
      ['Version', d.version]
    ]), el('p', { class: 'muted', text: 'The Jira token and the Teams addresses can only be set on the Raspberry Pi with: python3 monitor_camaras.py --configurar' }),
    el('h3', { text: 'Latest alerts' }),
    t.recientes && t.recientes.length ? el('div', { class: 'tabla' }, el('table', null,
      el('thead', null, el('tr', null, ['When', 'Alert', 'Chamber', 'To', 'Result'].map(function (x) { return el('th', { text: x }); }))),
      el('tbody', null, t.recientes.map(function (r) {
        return el('tr', null, el('td', { class: 'n', text: hora(r.hora, true) }), el('td', { text: r.tipo }), el('td', { text: r.eqpt || '' }),
          el('td', { text: r.destinatario || '' }), el('td', { text: textoResultado(r.resultado) + (r.detalle ? ' (' + r.detalle + ')' : '') }));
      })))) : el('p', { class: 'muted', text: 'No alerts have been sent yet.' })]);
  }

  function pintarPrueba() {
    var correo = el('input', { type: 'email', id: 'ajCorreo', placeholder: 'your.email@chamberlain.com' });
    var pin = el('input', { type: 'password', id: 'ajPin1', inputmode: 'numeric', autocomplete: 'off' });
    var msg = el('span', { class: 'mensaje', role: 'status' });
    var b = el('button', { type: 'submit', class: 'boton', text: 'Send a test alert' });
    var form = el('form', { class: 'formulario' }, el('div', { class: 'campos' },
      el('div', { class: 'campo' }, el('label', { for: 'ajCorreo', text: 'Email' }), correo),
      el('div', { class: 'campo' }, el('label', { for: 'ajPin1', text: 'Settings PIN' }), pin)),
      el('div', { class: 'acciones' }, b, msg));
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      b.disabled = true; msg.textContent = 'Sending…'; msg.className = 'mensaje';
      enviar('/api/ajustes/probar-aviso', { correo: correo.value, pin: pin.value }).then(function () {
        b.disabled = false; msg.textContent = 'Done: check your chat with the Flow bot in one or two minutes.'; msg.className = 'mensaje ok';
      }, function (e) { b.disabled = false; msg.textContent = e.message; msg.className = 'mensaje error'; });
    });
    reemplazar(AJ.prueba, [el('h3', { text: 'Test the Teams alerts' }), form]);
  }

  function editorCamara(c, i) {
    function campo(etiqueta, nodo, ayuda) {
      return el('div', { class: 'campo' }, el('label', { for: nodo.id, text: etiqueta }), nodo, ayuda ? el('small', { text: ayuda }) : null);
    }
    function texto(nombre, valor, extra) {
      return el('input', Object.assign({ type: 'text', id: 'cam' + i + nombre, value: valor === undefined || valor === null ? '' : valor, autocomplete: 'off', spellcheck: 'false' }, extra || {}));
    }
    function opciones(nombre, valores, actual) {
      var s = el('select', { id: 'cam' + i + nombre });
      valores.forEach(function (v) { s.appendChild(el('option', { value: v[0], text: v[1] })); });
      s.value = actual;
      return s;
    }
    var n = {
      eqpt: texto('eqpt', c.eqpt), nombre: texto('nombre', c.nombre), ubicacion: texto('ubicacion', c.ubicacion),
      tipo: opciones('tipo', AJ.datos.tipos.map(function (t) { return [t, TIPOS[t] || t]; }), c.tipo || 'smart12'),
      ip: texto('ip', c.ip, { inputmode: 'decimal' }), puerto: texto('puerto', c.puerto, { inputmode: 'numeric' }),
      unit_id: texto('unit', hay(c.unit_id) ? c.unit_id : 1, { inputmode: 'numeric' }),
      orden_palabras: opciones('orden', [['auto', 'Automatic'], ['baja-primero', 'Low word first'], ['alta-primero', 'High word first']], c.orden_palabras || 'auto'),
      tiempo_30059: opciones('t30059', [['por confirmar', 'To be confirmed'], ['programado', 'Programmed step time'], ['transcurrido', 'Elapsed time']], c.tiempo_30059 || 'por confirmar'),
      humedad: el('input', { type: 'checkbox', id: 'cam' + i + 'hum' }),
      activa: el('input', { type: 'checkbox', id: 'cam' + i + 'act' }),
      control: el('input', { type: 'checkbox', id: 'cam' + i + 'ctl' })
    };
    var dv = c.desviacion || {};
    var dvCampos = {
      temp: texto('dvt', hay(dv.temp) ? dv.temp : '', { inputmode: 'decimal', placeholder: '2' }),
      hum: texto('dvh', hay(dv.hum) ? dv.hum : '', { inputmode: 'decimal', placeholder: '5' }),
      minutos: texto('dvm', hay(dv.minutos) ? dv.minutos : '', { inputmode: 'numeric', placeholder: '10' }),
      llegar: texto('dvl', hay(dv.llegar) ? dv.llegar : '', { inputmode: 'numeric', placeholder: '120' })
    };
    n.humedad.checked = c.humedad !== false;
    n.activa.checked = c.activa !== false;
    n.control.checked = !!c.control;
    var quitar = el('button', { type: 'button', class: 'boton chico peligro', text: 'Remove from the list' });
    var caja = el('fieldset', { class: 'bloque' },
      el('legend', { text: c.eqpt || 'New chamber' }),
      el('div', { class: 'campos' },
        campo('EQPT', n.eqpt), campo('Name', n.nombre), campo('Location', n.ubicacion), campo('Controller', n.tipo),
        campo('IP', n.ip), campo('Port', n.puerto, 'Empty = factory default'), campo('Unit ID', n.unit_id, 'Smart 1.2 and F4T only'),
        campo('Word order', n.orden_palabras), campo('Registers 30059 to 30061', n.tiempo_30059, 'Smart 1.2 only')),
      el('div', { class: 'campos' },
        campo('Deviation ± °C', dvCampos.temp, 'Empty = 2'), campo('Deviation ± %RH', dvCampos.hum, 'Empty = 5'),
        campo('Minutes in a row before alerting', dvCampos.minutos, 'Empty = 10'), campo('Minutes to reach the setpoint', dvCampos.llegar, 'Empty = 120')),
      el('div', { class: 'acciones' }, el('label', { class: 'check' }, n.humedad, 'Has humidity'),
        el('label', { class: 'check' }, n.activa, 'Read it (active)'),
        el('label', { class: 'check' }, n.control, 'Allow control from the app (Smart 1.2 only)'), quitar));
    quitar.addEventListener('click', function () {
      if (!window.confirm('Remove ' + (n.eqpt.value || 'this chamber') + ' from the list? Its history is not deleted.')) { return; }
      AJ.lista = AJ.lista.filter(function (x) { return x !== item; });
      caja.parentNode.removeChild(caja);
    });
    var item = { caja: caja, leer: function () {
      var r = Object.assign({}, c, { eqpt: n.eqpt.value.trim(), nombre: n.nombre.value.trim(), ubicacion: n.ubicacion.value.trim(),
        tipo: n.tipo.value, ip: n.ip.value.trim(), puerto: n.puerto.value.trim(), unit_id: n.unit_id.value.trim(),
        orden_palabras: n.orden_palabras.value, tiempo_30059: n.tiempo_30059.value, humedad: n.humedad.checked, activa: n.activa.checked,
        control: n.control.checked });
      var desv = {};
      Object.keys(dvCampos).forEach(function (k) { var v = dvCampos[k].value.trim(); if (v) { desv[k] = v; } });
      r.desviacion = desv;
      return r;
    } };
    return item;
  }

  function pintarCamarasAjustes(d) {
    AJ.datos = d;
    AJ.lista = d.camaras.map(function (c, i) { return editorCamara(c, i); });
    var contenedor = el('div', { class: 'formulario' }, AJ.lista.map(function (x) { return x.caja; }));
    var nueva = el('button', { type: 'button', class: 'boton', text: 'Add chamber' });
    var pin = el('input', { type: 'password', id: 'ajPin2', inputmode: 'numeric', autocomplete: 'off' });
    var guardar = el('button', { type: 'button', class: 'boton primario', text: 'Save and restart the monitor' });
    var msg = el('span', { class: 'mensaje', role: 'status' });
    var contador = d.camaras.length;
    nueva.addEventListener('click', function () {
      var item = editorCamara({ tipo: 'smart12', activa: true, humedad: true }, contador++);
      AJ.lista.push(item);
      contenedor.appendChild(item.caja);
    });
    guardar.addEventListener('click', function () {
      guardar.disabled = true; msg.textContent = 'Saving…'; msg.className = 'mensaje';
      enviar('/api/ajustes/camaras', { pin: pin.value, camaras: AJ.lista.map(function (x) { return x.leer(); }) }).then(function () {
        msg.textContent = 'Saved. The monitor restarts; the page reloads by itself in a few seconds.'; msg.className = 'mensaje ok';
        setTimeout(function () { location.reload(); }, 9000);
      }, function (e) { guardar.disabled = false; msg.textContent = e.message; msg.className = 'mensaje error'; });
    });
    reemplazar(AJ.camaras, [el('h3', { text: 'Chambers' }),
      el('p', { class: 'muted', text: 'Same as camaras.json. When you save, the monitor checks the data, keeps a copy of the previous file and restarts.' }),
      contenedor,
      el('div', { class: 'acciones' }, nueva),
      el('div', { class: 'campos' }, el('div', { class: 'campo' }, el('label', { for: 'ajPin2', text: 'Settings PIN' }), pin)),
      el('div', { class: 'acciones' }, guardar, msg)]);
  }

  // ---------------------------------------------------------------- pedir datos
  function cargarTablero() {
    app.pidiendo = true;
    pedir('/api/camaras').then(function (d) {
      app.pidiendo = false;
      avisoVivo();
      document.getElementById('titulo').textContent = d.titulo;
      document.getElementById('version').textContent = 'Monitor ' + d.version + '.';
      ponerModo(d.control || []);
      if (location.hash.length > 1) { return; }
      pintarTablero(d);
    }).catch(function () { app.pidiendo = false; avisoCaido(); });
  }

  function cargarDetalle(eqpt) {
    if (!D || D.eqpt !== eqpt) {
      armarDetalle(eqpt);
      app.historial = null;
      app.ultimoHist = 0;
      app.ultimoArch = 0;
      app.ultimoUso = 0;
    }
    app.pidiendo = true;
    pedir('/api/camara/' + encodeURIComponent(eqpt)).then(function (det) {
      app.pidiendo = false;
      avisoVivo();
      if (!D || D.eqpt !== eqpt) { return; }
      pintarDetalle(det);
      var t = Date.now();
      if (t - app.ultimoHist > 60000) { cargarHistorial(); }
      if (t - app.ultimoArch > 60000) { cargarArchivos(); }
      if (t - app.ultimoUso > 300000) { cargarUso(); }
    }).catch(function (e) {
      app.pidiendo = false;
      if (e && /No hay ninguna cámara/.test(e.message || '')) {
        D = null;
        avisoVivo();
        reemplazar(vista, [el('a', { class: 'volver', href: '#', text: '← All chambers' }),
          el('p', { class: 'vacio', text: 'There is no chamber ' + eqpt + ' in camaras.json.' })]);
        return;
      }
      avisoCaido();
    });
  }

  function cargarHistorial() {
    if (!D) { return; }
    var eqpt = D.eqpt;
    app.ultimoHist = Date.now();
    pedir('/api/historial/' + encodeURIComponent(eqpt) + '?horas=' + app.horas).then(function (h) {
      if (!D || D.eqpt !== eqpt) { return; }
      app.historial = h;
      pintarGraficas();
    }).catch(function () { app.ultimoHist = 0; });
  }

  function cargarArchivos() {
    if (!D) { return; }
    var eqpt = D.eqpt;
    app.ultimoArch = Date.now();
    pedir('/api/archivos/' + encodeURIComponent(eqpt)).then(function (r) {
      if (!D || D.eqpt !== eqpt) { return; }
      pintarArchivos(eqpt, r.archivos);
    }).catch(function () { app.ultimoArch = 0; });
  }

  function cargarUso() {
    if (!D) { return; }
    var eqpt = D.eqpt;
    app.ultimoUso = Date.now();
    pedir('/api/uso/' + encodeURIComponent(eqpt) + '?dias=' + app.diasUso).then(function (r) {
      if (!D || D.eqpt !== eqpt) { return; }
      pintarUso(r);
    }).catch(function () { app.ultimoUso = 0; });
  }

  var ultimaVista = { fila: 0, planeacion: 0, ajustes: 0 };
  function cargarFila(forzar) {
    if (!FILA) { armarFila(); }
    app.pidiendo = true;
    pedir('/api/fila').then(function (d) {
      app.pidiendo = false;
      avisoVivo();
      if (!FILA || location.hash !== '#fila') { return; }
      pintarFila(d);
    }).catch(function () { app.pidiendo = false; avisoCaido(); });
  }
  function cargarPlan() {
    if (!PLAN) { armarPlan(); }
    app.pidiendo = true;
    pedir('/api/planeacion').then(function (d) {
      app.pidiendo = false;
      avisoVivo();
      if (!PLAN || location.hash !== '#planeacion') { return; }
      pintarPlan(d);
    }).catch(function () { app.pidiendo = false; avisoCaido(); });
  }
  function cargarAjustes() {
    if (!AJ) { armarAjustes(); }
    app.pidiendo = true;
    pedir('/api/ajustes').then(function (d) {
      app.pidiendo = false;
      avisoVivo();
      if (!AJ || location.hash !== '#ajustes') { return; }
      pintarEstadoAjustes(d);
      if (!AJ.cargado) {
        AJ.cargado = true;
        pintarPrueba();
        pintarCamarasAjustes(d);
      }
    }).catch(function () { app.pidiendo = false; avisoCaido(); });
  }

  function rutaActual() {
    var h = '';
    try { h = decodeURIComponent(location.hash.replace(/^#/, '')); } catch (e) { h = ''; }
    return h;
  }

  function ciclo(forzar) {
    if (document.hidden || (app.pidiendo && !forzar)) { return; }
    var r = rutaActual();
    marcarMenu(RUTAS.indexOf(r) >= 0 ? r : '');
    if (r !== 'fila') { FILA = null; }
    if (r !== 'planeacion') { PLAN = null; }
    if (r !== 'ajustes') { AJ = null; }
    if (RUTAS.indexOf(r) >= 0 || !r) { D = null; }
    var ahora = Date.now();
    if (r === 'fila') {
      if (forzar || !FILA || ahora - ultimaVista.fila > 15000) { ultimaVista.fila = ahora; cargarFila(); }
    } else if (r === 'planeacion') {
      if (forzar || !PLAN || ahora - ultimaVista.planeacion > 30000) { ultimaVista.planeacion = ahora; cargarPlan(); }
    } else if (r === 'ajustes') {
      if (forzar || !AJ || ahora - ultimaVista.ajustes > 30000) { ultimaVista.ajustes = ahora; cargarAjustes(); }
    } else if (r) {
      cargarDetalle(r);
    } else {
      cargarTablero();
    }
  }

  var esperaResize = null;
  window.addEventListener('resize', function () {
    clearTimeout(esperaResize);
    esperaResize = setTimeout(function () {
      pintarGraficas();
      if (D && D.ultimosDiasUso) { barrasUso(D.usoBarras, D.ultimosDiasUso); }
    }, 200);
  });
  window.addEventListener('hashchange', function () {
    app.pidiendo = false;
    window.scrollTo(0, 0);
    ciclo(true);
  });
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { ciclo(true); } });

  ciclo(true);
  setInterval(ciclo, CADA_MS);
})();
