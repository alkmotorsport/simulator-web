"""
Tunel rapido de Cloudflare (trycloudflare.com): da a la web de la raspi una
direccion publica con HTTPS valido sin abrir puertos ni tener dominio. La
raspi abre la conexion hacia fuera, asi que vale en casa y en el circuito
(con el movil compartiendo datos).

La direccion cambia en cada arranque de cloudflared: se avisa con
al_cambiar(url) y telemetria.py la anuncia en el repo de datos (raspi.json),
de donde la toman la app y el portal de admin. Solo se avisa cuando ya
responde por Cloudflare y los DNS publicos (1.1.1.1 y 8.8.8.8) la conocen: si
un navegador la consulta antes, recuerda "no existe" durante un minuto. Antes
se esperaban siempre 30 s; ahora solo lo que haga falta (30 s como mucho).

Al arrancar sin internet todavia (la wifi tarda), no se lanza cloudflared
hasta que la hay: cada intento fallido alargaba la espera (5, 10, 20... s).
Si Cloudflare limita los tuneles nuevos (429 tras muchos reinicios), se
espera mas entre intentos para no alargar el bloqueo.

Limitaciones del tunel rapido: sin garantias de Cloudflare, y retiene el
streaming (SSE); por eso la app usa /api/vivo (consultas) cuando va por el
tunel. Instalacion en la Pi (binario oficial, ARM):
  curl -L -o /tmp/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm
  sudo install -m755 /tmp/cloudflared /usr/local/bin/cloudflared
"""

import collections
import json
import re
import shutil
import random
import socket
import struct
import subprocess
import threading
import time
import urllib.request

# las del tunel son palabras con guiones; asi no se confunde con
# https://api.trycloudflare.com, que sale en los mensajes de error
URL = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com")
API = "api.trycloudflare.com"
DOH = ("https://cloudflare-dns.com/dns-query?name={}&type=A",
       "https://dns.google/resolve?name={}&type=A")


def _hay_internet():
    try:
        socket.getaddrinfo(API, 443)
        return True
    except OSError:
        return False


NS = ("kevin.ns.cloudflare.com", "marjory.ns.cloudflare.com")   # de trycloudflare.com


def _autoritativo(host):
    """El servidor de nombres de trycloudflare.com ya tiene el host. Se le
    pregunta a el directamente (UDP, sin recursion) porque no guarda nada:
    preguntar antes de tiempo a un DNS normal hace que recuerde "no existe"
    60 s, y eso retrasaba que la raspi (y los demas) llegaran al tunel."""
    qid = random.randint(0, 0xFFFF)
    q = struct.pack(">HHHHHH", qid, 0, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in host.split(".")) + b"\0"
    q += struct.pack(">HH", 1, 1)                   # A, IN
    for ns in NS:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
                so.settimeout(2)
                so.sendto(q, (socket.gethostbyname(ns), 53))
                r = so.recv(512)
            rid, flags, _, ancount = struct.unpack(">HHHH", r[:8])
            if rid == qid:
                return flags & 0xF == 0 and ancount > 0
        except OSError:
            continue
    return False


def _resuelve(plantilla, host):
    """El DNS publico de la plantilla ya conoce el host (DNS sobre HTTPS)."""
    try:
        req = urllib.request.Request(plantilla.format(host),
                                     headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            j = json.load(r)
        return j.get("Status") == 0 and any(a.get("type") == 1 for a in j.get("Answer", []))
    except Exception:
        return False


class Tunel:
    def __init__(self, puerto, https, al_cambiar):
        self.origen = "{}://localhost:{}".format("https" if https else "http", puerto)
        self.https = https
        self.al_cambiar = al_cambiar
        self.url = None
        self.proc = None
        self.parado = False

    def arrancar(self):
        if not shutil.which("cloudflared"):
            print("Tunel desactivado: falta cloudflared (ver tunel.py)")
            return self
        threading.Thread(target=self._bucle, daemon=True, name="tunel").start()
        return self

    def detener(self):
        self.parado = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def _cambiar(self, url):
        if url != self.url:
            self.url = url
            try:
                self.al_cambiar(url)
            except Exception as e:
                print("\n[tunel] " + str(e))

    def _cuando_responda(self, url, proc, t0, limite=180):
        host = url.split("//", 1)[1]
        vivo = lambda: proc.poll() is None and not self.parado
        # 0) existe en su servidor de nombres (antes, nadie pregunta a un DNS normal)
        while time.monotonic() - t0 < limite and vivo() and not _autoritativo(host):
            time.sleep(1)
        t_dns = time.monotonic() - t0
        # 1) responde por Cloudflare (desde la raspi) y 2) lo conocen los DNS
        # publicos: las dos esperan a lo mismo (que se propague), asi que a la
        # vez. Los DNS, como mucho 30 s despues de que responda.
        t_resp = None
        dns_ok = False
        while vivo():
            ahora = time.monotonic()
            if t_resp is None:
                if ahora - t0 > limite:
                    print("\n[tunel] {} no responde: se reintenta".format(url))
                    proc.terminate()        # otro cloudflared, otra direccion
                    return
                try:
                    urllib.request.urlopen(url + "/api/raspi", timeout=10).read()
                    t_resp = time.monotonic() - t0
                except Exception:
                    pass
            if not dns_ok:
                dns_ok = all(_resuelve(d, host) for d in DOH)
            if t_resp is not None and (dns_ok or time.monotonic() - t0 - t_resp > 30):
                break
            time.sleep(1)
        if vivo():
            print("\nTunel: {} (listo en {:.0f} s: existe a los {:.0f} s, responde a los {:.0f} s)".format(
                url, time.monotonic() - t0, t_dns, t_resp))
            self._cambiar(url)

    def _bucle(self):
        espera = 5
        while not self.parado:
            # sin internet cloudflared sale enseguida y cada fallo alarga la
            # espera: mejor esperar a que haya red y lanzarlo entonces
            while not self.parado and not _hay_internet():
                time.sleep(2)
            if self.parado:
                break
            # http2 (TCP 443) y no QUIC (UDP 7844): por el punto de acceso de un
            # movil, algunas operadoras bloquean o estrangulan ese UDP
            orden = ["cloudflared", "tunnel", "--no-autoupdate", "--protocol", "http2",
                     "--url", self.origen]
            if self.https:
                orden.append("--no-tls-verify")     # el certificado local es autofirmado
            t0 = time.monotonic()
            sin_tunel = False
            ultimas = collections.deque(maxlen=3)
            try:
                self.proc = subprocess.Popen(orden, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT,
                                             universal_newlines=True)
                for linea in self.proc.stdout:
                    ultimas.append(linea.strip()[-120:])
                    if "failed to request quick Tunnel" in linea:
                        sin_tunel = True
                        print("\n[tunel] Cloudflare no da tunel: " + linea.strip()[-120:])
                    m = URL.search(linea)
                    if m:
                        threading.Thread(target=self._cuando_responda,
                                         args=(m.group(0), self.proc, t0), daemon=True).start()
                self.proc.wait()
                if not self.parado:
                    print("\n[tunel] cloudflared salio (codigo {}) tras {:.0f} s: {}".format(
                        self.proc.returncode, time.monotonic() - t0, " | ".join(ultimas)))
            except OSError as e:
                print("\n[tunel] " + str(e))
            self._cambiar(None)
            if self.parado:
                break
            if time.monotonic() - t0 > 300:
                espera = 5                  # funciono un rato: reintento rapido
            elif sin_tunel:
                espera = min(max(espera, 60) * 2, 600)   # limite de Cloudflare: paciencia
            else:
                espera = min(espera * 2, 120)
            time.sleep(espera)
