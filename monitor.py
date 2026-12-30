#!/usr/bin/env python3
"""Vigilante de apagones: consulta la API de NOOR y avisa por ntfy cuando
se va o vuelve la luz de la calle (red eléctrica).

Variables de entorno (o .env):
    NOOR_TOKEN   token de la app NOOR (cabecera Authorization)
    NOOR_SN      número de serie del inversor
    NTFY_TOPIC   tema de ntfy al que estás suscrito en el iPhone
    NTFY_SERVER  opcional, por defecto https://ntfy.sh
    PUSHOVER_USER, PUSHOVER_TOKEN  opcionales: también envía por Pushover
                 (alertas críticas en iOS para los avisos de prioridad máxima)
    LOW_SOC      opcional, % de batería para avisar durante un apagón (defecto 30)
    TZ_NAME      opcional, zona horaria de la planta (defecto America/Santo_Domingo)
    STATE_FILE   opcional, defecto state.json

Uso:
    python3 monitor.py           # una comprobación (lo que hace GitHub Actions)
    python3 monitor.py --test    # manda una notificación de prueba
    python3 monitor.py --dry-run # no manda nada, solo imprime
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from noor_client import NoorClient, NoorError, TokenExpired, load_env

GRID_VOLTAGE_IDS = [11480, 11481]  # aPhaseGridVoltage, bPhaseGridVoltage
HOUSE_IDS = [11463, 11464, 22912]  # aPhaseLoadVoltage, bPhaseLoadVoltage, allLoadPower
GRID_ON_VOLTS = 50.0
STALE_MINUTES = 30
TOKEN_FAILS = 3  # comprobaciones seguidas con token rechazado antes de avisar


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if not v:
        sys.exit(f"Falta la variable {name}")
    return v


# ---------- notificaciones ----------

# Prioridad ntfy (1-5) -> Pushover (-2..2). 2 = emergencia: alerta crítica en iOS
# (si está activada en Pushover) y se repite cada PUSHOVER_RETRY s hasta que la confirmes.
PUSHOVER_PRIORITY = {1: -1, 2: -1, 3: 0, 4: 1, 5: 2}
PUSHOVER_RETRY = 60      # segundos entre repeticiones (mínimo 30)
PUSHOVER_EXPIRE = 1800   # deja de repetir a los 30 min


def _send_ntfy(title: str, message: str, priority: int, tags: list[str]) -> None:
    body = {"topic": env("NTFY_TOPIC"), "title": title, "message": message,
            "priority": priority, "tags": tags}
    req = urllib.request.Request(
        os.environ.get("NTFY_SERVER", "https://ntfy.sh"),
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def _send_pushover(title: str, message: str, p: int) -> None:
    form = {"token": os.environ["PUSHOVER_TOKEN"], "user": os.environ["PUSHOVER_USER"],
            "title": title, "message": message, "priority": p}
    if p == 2:
        form.update(retry=PUSHOVER_RETRY, expire=PUSHOVER_EXPIRE)
    req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                 data=urllib.parse.urlencode(form).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def notify(title: str, message: str, *, priority: int = 3, tags: list[str] | None = None,
           pushover_priority: int | None = None, dry_run: bool = False) -> None:
    """Envía a ntfy y, si está configurado, a Pushover. Si un canal falla, sigue con el otro."""
    print(f"🔔 {title} — {message}")
    if dry_run:
        return
    channels = [("ntfy", lambda: _send_ntfy(title, message, priority, tags or []))]
    if os.environ.get("PUSHOVER_USER") and os.environ.get("PUSHOVER_TOKEN"):
        pp = pushover_priority if pushover_priority is not None else PUSHOVER_PRIORITY.get(priority, 0)
        channels.append(("pushover", lambda: _send_pushover(title, message, pp)))
    errors = []
    for name, send in channels:
        try:
            send()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            print(f"Error enviando por {name}: {e}", file=sys.stderr)
    if len(errors) == len(channels):
        raise RuntimeError("No se pudo enviar por ningún canal: " + "; ".join(errors))


# ---------- estado entre ejecuciones ----------

def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=1, ensure_ascii=False))


# ---------- lectura de la red ----------

def grid_series(c: NoorClient, sn: str, today: dt.date) -> list[dict]:
    """Puntos (cada 5 min) con voltaje de red, de ayer y hoy, sin los vacíos."""
    pts: list[dict] = []
    for day in (today - dt.timedelta(days=1), today):
        for p in c.chart(sn, GRID_VOLTAGE_IDS + HOUSE_IDS, day) or []:
            if p.get("aPhaseGridVoltage") is not None and p.get("bPhaseGridVoltage") is not None:
                pts.append(p)
    return pts


def missing_phases(p: dict) -> list[str]:
    """Fases de la calle sin voltaje: [], ["A"], ["B"] o ["A", "B"]."""
    return [name for name, key in (("A", "aPhaseGridVoltage"), ("B", "bPhaseGridVoltage"))
            if float(p.get(key) or 0) <= GRID_ON_VOLTS]


def is_on(p: dict) -> bool:
    """Hay luz solo si están las dos fases: si falta una, el inversor se desconecta
    de la calle y la casa funciona con la batería."""
    return not missing_phases(p)


def transition_time(pts: list[dict], on: bool) -> str:
    """Hora del primer punto del estado actual tras el último cambio."""
    t = pts[-1]["time"]
    for p in reversed(pts):
        if is_on(p) != on:
            break
        t = p["time"]
    return t


def house_cuts(pts: list[dict]) -> list[dict]:
    """Cortes de la salida del inversor a la casa: inicio, fin (None si sigue),
    fases sin voltaje, si había luz de la calle y consumo en la lectura anterior."""
    cuts: list[dict] = []
    prev = None
    for p in pts:
        if p.get("aPhaseLoadVoltage") is None or p.get("bPhaseLoadVoltage") is None:
            continue
        missing = [name for name, key in (("A", "aPhaseLoadVoltage"), ("B", "bPhaseLoadVoltage"))
                   if float(p[key]) <= GRID_ON_VOLTS]
        is_open = bool(cuts) and cuts[-1]["end"] is None
        if missing and not is_open:
            cuts.append({"start": p["time"], "end": None, "missing": missing, "grid": is_on(p),
                         "load": prev.get("allLoadPower") if prev else None})
        elif not missing and is_open:
            cuts[-1]["end"] = p["time"]
        prev = p
    return cuts


def check_house(pts: list[dict], state: dict, snap: str, tz: ZoneInfo, dry_run: bool) -> None:
    """Avisa de cada corte en la casa una vez, aunque ya haya terminado, y de la vuelta."""
    cuts = house_cuts(pts)
    first_run = "house_alerted" not in state
    alerted = set(state.get("house_alerted") or [])
    for cut in cuts:
        start, end = cut["start"], cut["end"]
        dur = ""
        if end:
            minutes = (parse_local(end, tz) - parse_local(start, tz)).total_seconds() / 60
            dur = f" Duró unos {fmt_duration(minutes)} (hay una lectura cada 5 min)."
        if start not in alerted:
            if not first_run:
                what = "la casa" if len(cut["missing"]) == 2 else f"la fase {cut['missing'][0]} de la casa"
                grid = "Sí hay luz de la calle" if cut["grid"] else "Tampoco hay luz de la calle"
                if end:
                    grid = grid.replace("hay", "había")
                load = f" Consumo antes del corte: {float(cut['load']):.1f} kW." if cut["load"] is not None else ""
                if end:
                    notify("🏠 Hubo un corte en la casa",
                           f"El inversor dejó sin corriente {what} a las {start[-5:]} y ya volvió "
                           f"(lectura de las {end[-5:]}). {grid}.{load}{snap}",
                           priority=5, tags=["house"], pushover_priority=1, dry_run=dry_run)
                else:
                    notify("🏠 La casa se quedó sin corriente",
                           f"El inversor no da corriente a {what} desde las {start[-5:]}. {grid}.{load}{snap}",
                           priority=5, tags=["house", "warning"], dry_run=dry_run)
            alerted.add(start)
        elif end and state.get("house_open") == start:
            notify("🏠 Volvió la corriente a la casa",
                   f"El inversor alimenta la casa de nuevo desde las {end[-5:]}.{dur}{snap}",
                   priority=5, tags=["house"], pushover_priority=1, dry_run=dry_run)
    state["house_open"] = cuts[-1]["start"] if cuts and cuts[-1]["end"] is None else None
    state["house_alerted"] = sorted(alerted & {cut["start"] for cut in cuts})


def fmt_duration(minutes: float) -> str:
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def snapshot(rt: dict) -> str:
    """Resumen de los datos actuales del inversor para añadir a cada aviso."""
    bat = float(rt.get("batPower") or 0)
    flow = "cargando" if bat > 0 else "descargando" if bat < 0 else "en reposo"
    return (
        f"\n\n📊 Ahora ({(rt.get('lastUpdateTime') or '')[-8:-3]}):\n"
        f"☀️ Solar {float(rt.get('pvPower') or 0):.2f} kW\n"
        f"🏠 Consumo {float(rt.get('loadPower') or 0):.2f} kW\n"
        f"🔌 Red {abs(float(rt.get('gridPower') or 0)):.2f} kW\n"
        f"🔋 Batería {rt.get('batSoc')}% · {abs(bat):.2f} kW {flow} · {rt.get('batVoltage')} V"
    )


def parse_local(s: str, tz: ZoneInfo) -> dt.datetime:
    fmt = "%Y-%m-%d %H:%M:%S" if s.count(":") == 2 else "%Y-%m-%d %H:%M"
    return dt.datetime.strptime(s, fmt).replace(tzinfo=tz)


# ---------- principal ----------

def check(dry_run: bool) -> int:
    tz = ZoneInfo(os.environ.get("TZ_NAME", "America/Santo_Domingo"))
    now = dt.datetime.now(tz)
    state_path = Path(os.environ.get("STATE_FILE", "state.json"))
    state = load_state(state_path)
    low_soc = int(os.environ.get("LOW_SOC", "30"))
    sn = env("NOOR_SN")
    c = NoorClient(env("NOOR_TOKEN"))

    try:
        rt = c.realtime_raw(sn)
        pts = grid_series(c, sn, now.date())
    except TokenExpired as e:
        # NOOR a veces devuelve "token expired" de forma pasajera: solo avisamos
        # si falla TOKEN_FAILS veces seguidas (~15 min).
        state["token_fails"] = int(state.get("token_fails") or 0) + 1
        print(f"Token rechazado ({state['token_fails']}/{TOKEN_FAILS}): {e}")
        if state["token_fails"] >= TOKEN_FAILS and not state.get("token_alert"):
            notify("⚠️ Vigilante de luz detenido",
                   "NOOR rechaza el token desde hace ~15 min. Si no se arregla solo, "
                   "hay que capturar uno nuevo y actualizar el secret NOOR_TOKEN.",
                   priority=4, tags=["warning"], dry_run=dry_run)
            state["token_alert"] = True
        save_state(state_path, state)
        return 0
    except NoorError as e:
        print(f"API no disponible: {e} (se reintentará en la próxima ejecución)")
        return 0
    if state.get("token_alert"):
        notify("✅ Vigilante de luz funcionando de nuevo",
               "NOOR vuelve a aceptar el token; los avisos siguen activos.",
               priority=3, tags=["white_check_mark"], dry_run=dry_run)
    state["token_alert"] = False
    state["token_fails"] = 0

    # ¿El inversor está reportando?
    last_update = parse_local(rt.get("lastUpdateTime") or "1970-01-01 00:00:00", tz)
    stale_min = (now - last_update).total_seconds() / 60
    if not rt.get("online") or stale_min > STALE_MINUTES:
        if not state.get("stale_alert"):
            notify("📡 Inversor sin conexión",
                   f"NOOR no recibe datos desde {last_update:%H:%M} ({fmt_duration(stale_min)}). "
                   "Puede ser el internet de casa o un apagón largo.",
                   priority=3, tags=["satellite"], dry_run=dry_run)
            state["stale_alert"] = True
        save_state(state_path, state)
        print(f"Datos viejos ({fmt_duration(stale_min)}); no cambio el estado de la red.")
        return 0
    if state.get("stale_alert"):
        notify("📡 Inversor conectado de nuevo", "NOOR vuelve a recibir datos.",
               priority=2, tags=["satellite"], dry_run=dry_run)
        state["stale_alert"] = False

    if not pts:
        print("Sin puntos de voltaje de red todavía.")
        save_state(state_path, state)
        return 0

    on = is_on(pts[-1])
    soc = rt.get("batSoc")
    snap = snapshot(rt)
    prev = state.get("grid")
    since = transition_time(pts, on)
    print(f"{now:%Y-%m-%d %H:%M} red={'ON' if on else 'OFF'} (desde {since}) "
          f"V={pts[-1].get('aPhaseGridVoltage')}/{pts[-1].get('bPhaseGridVoltage')} "
          f"batería={soc}% estado_anterior={prev}")

    if prev is None:
        print("Primera ejecución: guardo el estado sin avisar.")
    elif prev == "on" and not on:
        missing = missing_phases(pts[-1])
        if len(missing) == 1:
            title = "⚡ Falta una fase de la calle"
            text = f"Sin fase {missing[0]} desde las {since[-5:]}. La casa funciona con la batería."
        else:
            title = "⚡ Se fue la luz"
            text = f"Sin corriente de la calle desde las {since[-5:]}."
        notify(title, text + snap,
               priority=5, tags=["warning", "electric_plug"], dry_run=dry_run)
    elif prev == "off" and on:
        start = state.get("since")
        dur = ""
        if start:
            dur = f" Duró {fmt_duration((parse_local(since, tz) - parse_local(start, tz)).total_seconds() / 60)}."
        notify("💡 Volvió la luz",
               f"Corriente de la calle desde las {since[-5:]}.{dur}{snap}",
               priority=5, tags=["bulb"], pushover_priority=1,  # crítica en iOS si activas "high"
               dry_run=dry_run)

    if not on and soc is not None and int(soc) <= low_soc and not state.get("low_soc_alert"):
        notify("🔋 Batería baja durante el apagón",
               f"La batería está al {soc}% y sigue sin luz de la calle.{snap}",
               priority=5, tags=["battery"], dry_run=dry_run)
        state["low_soc_alert"] = True
    if on:
        state["low_soc_alert"] = False

    check_house(pts, state, snap, tz, dry_run)

    if prev != ("on" if on else "off"):
        state["since"] = since
    state["grid"] = "on" if on else "off"
    state["checked"] = now.isoformat(timespec="minutes")
    save_state(state_path, state)
    return 0


def main() -> int:
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("--test", action="store_true", help="enviar notificación de prueba")
    p.add_argument("--dry-run", action="store_true", help="no enviar notificaciones")
    a = p.parse_args()
    if a.test:
        msg = "Si ves esto, las notificaciones funcionan."
        try:
            msg += snapshot(NoorClient(env("NOOR_TOKEN")).realtime_raw(env("NOOR_SN")))
        except NoorError as e:
            msg += f"\n(No pude leer los datos actuales: {e})"
        notify("✅ Prueba del vigilante de luz", msg, priority=5,
               tags=["white_check_mark"], dry_run=a.dry_run)
        return 0
    return check(a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
