#!/usr/bin/env python3
"""Renueva el token de Instagram (dura 60 días) antes de que venza.

Instagram permite extender un token de larga duración llamando a refresh_access_token: el token nuevo vale
otros 60 días. Se intenta cada 7 días. El token NUNCA se guarda en el repositorio (es público): se escribe en
un archivo temporal del runner y el paso siguiente del workflow lo guarda como secreto IG_TOKEN con GH_PAT.
En el repositorio solo queda la fecha de la última renovación (historias/token_renovado.json)."""
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("IG_TOKEN", "").strip()
SALIDA = os.environ.get("TOKEN_NUEVO_ARCHIVO", "")
CADA = dt.timedelta(days=7)


def main():
    if not TOKEN or not SALIDA or not os.environ.get("GH_PAT"):
        print("Renovación automática desactivada (falta IG_TOKEN o GH_PAT).")
        return
    p = os.path.join(BASE, "token_renovado.json")
    try:
        reg = json.load(open(p))
    except Exception:
        reg = {}
    ahora = dt.datetime.now(dt.timezone.utc)
    ultimo = reg.get("renovado")
    if ultimo and ahora - dt.datetime.fromisoformat(ultimo) < CADA and not os.environ.get("FORZAR_RENOVACION"):
        print("Token renovado hace menos de 7 días:", ultimo)
        return
    url = "https://graph.instagram.com/refresh_access_token?" + urllib.parse.urlencode(
        {"grant_type": "ig_refresh_token", "access_token": TOKEN})
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            d = json.load(r)
    except urllib.error.HTTPError as ex:
        reg["error"] = f"{ex.code} {ex.read().decode()[:200]}"
        reg["intento"] = ahora.isoformat(timespec="minutes")
        json.dump(reg, open(p, "w"), ensure_ascii=False, indent=1)
        print("No se pudo renovar:", reg["error"], file=sys.stderr)
        return
    nuevo = d.get("access_token")
    if not nuevo:
        print("Respuesta sin token", file=sys.stderr)
        return
    print(f"::add-mask::{nuevo}")
    open(SALIDA, "w").write(nuevo)
    vence = ahora + dt.timedelta(seconds=int(d.get("expires_in") or 0))
    json.dump({"renovado": ahora.isoformat(timespec="minutes"), "vence": vence.isoformat(timespec="minutes")},
              open(p, "w"), ensure_ascii=False, indent=1)
    print("Token renovado; vence", vence.date())


if __name__ == "__main__":
    main()
