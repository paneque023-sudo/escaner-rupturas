"""
Escáner de rupturas de Hugo
===========================

Regla (velas DIARIAS, solo velas YA cerradas; resumen cada mañana a las 8):

  VENTA  -> la vela cierra por debajo de la directriz alcista
            Y por debajo de un soporte (nivel con 2 o más toques).
  COMPRA -> la vela cierra por encima de la directriz bajista
            Y por encima de una resistencia (nivel con 2 o más toques).

Para cada señal calcula un stop orientativo (encima/debajo del último
retesteo), un parcial (el siguiente mínimo/máximo relevante) y un objetivo
(el siguiente soporte/resistencia), dibuja el gráfico y lo manda por Telegram.

Uso:
  python escaner.py                      # escanea todos los activos y avisa
  python escaner.py --historico ^GSPC    # lista las señales pasadas de un activo
  python escaner.py --csv datos.csv --simbolo TEST --historico TEST
                                         # igual, con datos 1h de un CSV
"""

import argparse
import datetime as dt
import json
import os
import sys

import numpy as np
import pandas as pd

import activos

# ---------------------------------------------------------------- ajustes
K_PIVOTE = 4            # velas a cada lado para confirmar un mínimo/máximo
K_ZONA = 2              # giros pequeños que se usan para detectar zonas de consolidación
TOQUES_ZONA = 3         # toques mínimos para que una zona cuente
TOQUES_MIN = 2          # toques mínimos para un nivel normal (doble suelo/techo)
TOL_NIVEL_ATR = 0.5     # dos toques son "el mismo nivel" si distan menos de esto x ATR
VENTANA_RUPTURA = 6     # el precio tuvo que cerrar al otro lado del nivel en las últimas N velas
MAX_ROTURA = {"1d": 20, "4h": 40}   # la directriz tuvo que romperse hace como mucho N velas
MARCO = "1d"            # marco temporal en uso: "1d" (diario) o "4h"
HISTORIAL = "2y"        # historial diario que se descarga
VELAS_A_REVISAR = 2     # en cada pasada se miran las 2 últimas velas cerradas
K_MAYOR = 8             # velas a cada lado para un giro "mayor" (sirve de objetivo)
SEPARACION_MIN = 10     # velas mínimas entre los dos puntos de la directriz
PENDIENTE_MIN_ATR = 0.02  # pendiente mínima (x ATR por vela): descarta líneas casi planas
RB_MIN = 1.5            # beneficio/riesgo mínimo hasta el objetivo (si no hay objetivo claro, se avisa igual)
ZONA = "Europe/Madrid"

CARPETA = os.path.dirname(os.path.abspath(__file__))
ESTADO = os.path.join(CARPETA, "estado.json")
SALIDA = os.path.join(CARPETA, "salida")


# ---------------------------------------------------------------- velas
def velas_diarias(d, ahora=None):
    """Velas diarias sin la de hoy (que aún no ha cerrado)."""
    ahora = ahora or pd.Timestamp.now(tz="UTC")
    df = d.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if df.empty:
        return df
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    fechas = df.index.tz_convert("UTC").date
    return df[fechas < ahora.date()]


def velas(d, simbolo):
    return velas_diarias(d) if MARCO == "1d" else velas_4h(d, simbolo)


def velas_4h(df1h, simbolo, ahora=None):
    """Convierte velas de 1 h en velas de 4 h y quita la que aún no ha cerrado."""
    ahora = ahora or pd.Timestamp.now(tz="UTC")
    df = df1h.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if df.empty:
        return df
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df = df[df.index + pd.Timedelta(hours=1) <= ahora]      # fuera la vela de 1 h en curso
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}

    if activos.mercado_24h(simbolo):
        utc = df.tz_convert("UTC")
        v = utc.resample("4h").agg(agg).dropna()
        v = v[v.index + pd.Timedelta(hours=4) <= ahora]
        return v

    # Acciones e índices: bloques de 4 velas de 1 h desde la apertura de cada sesión
    filas, indices = [], []
    for _, dia in df.groupby(df.index.date):
        for i in range(0, len(dia), 4):
            trozo = dia.iloc[i:i + 4]
            completa = (
                len(trozo) == 4
                or i + 4 >= len(dia) and (ahora - trozo.index[-1]) >= pd.Timedelta(hours=2)
            )
            if not completa:
                continue
            filas.append({
                "Open": trozo["Open"].iloc[0], "High": trozo["High"].max(),
                "Low": trozo["Low"].min(), "Close": trozo["Close"].iloc[-1],
            })
            indices.append(trozo.index[0])
    return pd.DataFrame(filas, index=pd.DatetimeIndex(indices))


def calc_atr(df, n=14):
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return tr.rolling(n, min_periods=1).mean()


# ---------------------------------------------------------------- piezas del análisis
def pivotes(low, high, hasta, k=K_PIVOTE):
    """Mínimos y máximos confirmados (k velas a cada lado) que ya existían en la vela 'hasta'."""
    mins, maxs = [], []
    for i in range(k, hasta - k + 1):
        if low[i] == low[i - k:i + k + 1].min():
            mins.append(i)
        if high[i] == high[i - k:i + k + 1].max():
            maxs.append(i)
    return mins, maxs


def estructura(c, h, l, mins, maxs, t):
    """Regla de Hugo: un mínimo solo vale para la directriz si DESPUÉS el precio
    rompió (cerró por encima de) el máximo anterior a ese mínimo.
    Devuelve (mínimos válidos, máximos rotos). Los máximos rotos son los niveles
    importantes: al romperse pasan a ser soporte."""
    validos = []
    for i in mins:
        previos = [j for j in maxs if j < i]
        if previos and (c[i + 1:t] > h[previos[-1]]).any():
            validos.append(i)
    rotos = [j for j in maxs if (c[j + 1:t] > h[j]).any()]
    return validos, rotos


def niveles(precios, tol, minimo=None):
    """Agrupa precios de giro cercanos. Devuelve [(nivel, toques)] con 2+ toques."""
    if not precios:
        return []
    p = sorted(precios)
    grupos, actual = [], [p[0]]
    for x in p[1:]:
        if x - actual[-1] <= tol:
            actual.append(x)
        else:
            grupos.append(actual)
            actual = [x]
    grupos.append(actual)
    return [(float(np.mean(g)), len(g)) for g in grupos if len(g) >= (minimo or TOQUES_MIN)]


def directriz_alcista(low, close, mins, t, atr):
    """Busca la directriz alcista más reciente (dos mínimos crecientes) que el
    precio respetó hasta romperla. Devuelve (i1, p1, i2, p2, pendiente) o None."""
    for b in range(len(mins) - 1, 0, -1):
        i2 = mins[b]
        for a in range(b - 1, -1, -1):
            i1 = mins[a]
            if low[i1] >= low[i2] or i2 - i1 < SEPARACION_MIN:
                continue
            pend = (low[i2] - low[i1]) / (i2 - i1)
            if pend < PENDIENTE_MIN_ATR * atr[i2]:
                continue
            linea = low[i1] + pend * (np.arange(i1, t + 1) - i1)
            cierres = close[i1:t + 1]
            # respetada: entre i1 e i2 ningún cierre por debajo
            if (cierres[: i2 - i1 + 1] < linea[: i2 - i1 + 1]).any():
                continue
            # primera vela que cierra por debajo después de i2
            debajo = np.where(cierres[i2 - i1 + 1:] < linea[i2 - i1 + 1:])[0]
            if len(debajo) == 0:
                return (i1, low[i1], i2, low[i2], pend, None)
            rotura = i2 + 1 + int(debajo[0])
            if t - rotura > MAX_ROTURA[MARCO]:
                return None      # la directriz más reciente se rompió hace demasiado
            return (i1, low[i1], i2, low[i2], pend, rotura)
    return None


def senal_venta(o, h, l, c, atr, t):
    """¿La vela t da señal de VENTA? Devuelve un dict o None."""
    if t < 30:
        return None
    mins_todos, maxs = pivotes(l, h, t - 1)
    mins, maxs_rotos = estructura(c, h, l, mins_todos, maxs, t)
    d = directriz_alcista(l, c, mins, t, atr)
    if not d:
        return None
    i1, p1, i2, p2, pend, rotura = d
    linea_t = p1 + pend * (t - i1)
    linea_prev = p1 + pend * (t - 1 - i1)
    if c[t] >= linea_t:
        return None

    tol = TOL_NIVEL_ATR * atr[t]
    # niveles importantes: máximos que se rompieron (ahora soporte) y mínimos válidos
    # + dobles suelos/techos (2 toques) de cualquier giro
    # + zonas de consolidación: sitios donde el precio giró 3 o más veces (máximos y mínimos)
    zmin, zmax = pivotes(l, h, t - 1, K_ZONA)
    lvls = niveles([l[i] for i in mins] + [h[i] for i in maxs_rotos], tol, minimo=1) \
        + niveles([l[i] for i in zmin] + [h[i] for i in zmax], tol, minimo=TOQUES_ZONA)

    # soporte roto en esta vela: estaba cerrando por encima hace poco y ahora cierra debajo
    rotos = [
        (nv, tq) for nv, tq in lvls
        if c[t] < nv and c[max(0, t - VENTANA_RUPTURA):t].max() > nv
    ]
    if not rotos:
        return None
    # prioridad: el nivel con más toques (la zona más clara); a igualdad, el más cercano
    soporte, toques = max(rotos, key=lambda x: (x[1], -x[0]))

    # solo el momento en que se cumplen LAS DOS condiciones (no repetir en velas siguientes)
    if c[t - 1] < linea_prev and c[t - 1] < soporte:
        return None
    # una sola señal por directriz: si desde que se rompió ya se rompió otro soporte, no repetir
    if rotura is not None:
        for k in range(rotura, t):
            lin_k = p1 + pend * (k - i1)
            if c[k] < lin_k and any(c[k] < nv < c[max(0, k - VENTANA_RUPTURA):k].max() for nv, _ in lvls):
                return None

    # stop: encima del último retesteo (el último máximo de giro de las 20 velas previas);
    # si no lo hay, encima del máximo de la vela de ruptura y la anterior
    retest = [i for i in maxs if t - 20 <= i < t]
    if retest:
        base_stop, tipo_stop = h[retest[-1]], "encima del último retesteo"
    else:
        base_stop, tipo_stop = max(h[t], h[t - 1]), "encima de la vela de ruptura"
    stop = max(base_stop + 0.1 * atr[t], c[t] + 0.5 * atr[t])   # nunca pegado al precio

    # objetivo: el siguiente soporte por debajo
    mins_mayores, maxs_mayores = pivotes(l, h, t - 1, K_MAYOR)
    candidatos_obj = [nv for nv, _ in lvls] + [l[i] for i in mins_mayores] + [h[i] for i in maxs_mayores]
    debajo = [nv for nv in candidatos_obj if nv < c[t] - 1.0 * atr[t]]
    objetivo = max(debajo) if debajo else None

    # parcial: el mínimo de giro más alto que quede entre la entrada y el objetivo
    candidatos = [l[i] for i in mins if l[i] < c[t] - 0.3 * atr[t]
                  and (objetivo is None or l[i] > objetivo + 0.3 * atr[t])]
    parcial = max(candidatos) if candidatos else None

    riesgo = stop - c[t]
    rb = (c[t] - objetivo) / riesgo if objetivo is not None and riesgo > 0 else None
    if rb is not None and rb < RB_MIN:
        return None
    return {
        "dir": "venta", "t": t, "cierre": c[t], "nivel": soporte, "toques": toques,
        "linea": linea_t, "linea_pts": (i1, p1, i2, p2, pend), "rotura_linea": rotura,
        "stop": stop, "tipo_stop": tipo_stop, "parcial": parcial,
        "objetivo": objetivo, "rb": rb,
    }


def senal(df, t, direccion):
    """Señal de venta tal cual; la de compra es la misma regla con el gráfico invertido."""
    atr = calc_atr(df).values
    if direccion == "venta":
        s = senal_venta(df["Open"].values, df["High"].values, df["Low"].values,
                        df["Close"].values, atr, t)
        return s
    # espejo: los máximos pasan a ser mínimos
    s = senal_venta(-df["Open"].values, -df["Low"].values, -df["High"].values,
                    -df["Close"].values, atr, t)
    if not s:
        return None
    for k in ("cierre", "nivel", "linea", "stop", "parcial", "objetivo"):
        if s[k] is not None:
            s[k] = -s[k]
    i1, p1, i2, p2, pend = s["linea_pts"]
    s["linea_pts"] = (i1, -p1, i2, -p2, -pend)
    s["dir"] = "compra"
    s["tipo_stop"] = s["tipo_stop"].replace("encima", "debajo")
    return s


# ---------------------------------------------------------------- presentación
def num(x):
    """Formato español: 6.959,73"""
    if x is None:
        return "—"
    dec = 2 if abs(x) >= 10 else (4 if abs(x) >= 0.1 else 6)
    s = f"{x:,.{dec}f}"
    return s.replace(",", "_").replace(".", ",").replace("_", ".")


def hora_local(ts):
    return pd.Timestamp(ts).tz_convert(ZONA).strftime("%d/%m %H:%M")


def mensaje(simbolo, nombre, df, s):
    venta = s["dir"] == "venta"
    t0 = df.index[s["t"]]
    lineas = [
        f"{'🔴 VENTA' if venta else '🟢 COMPRA'} — <b>{nombre}</b> ({simbolo})",
        (f"Vela DIARIA del {pd.Timestamp(t0).strftime('%d/%m/%Y')}" if MARCO == "1d"
         else f"Vela de 4H cerrada (inicio {hora_local(t0)}, hora España)"),
        f"Cierre: <b>{num(s['cierre'])}</b>",
        f"Rompe {'soporte' if venta else 'resistencia'} {num(s['nivel'])} ({s['toques']} toques) "
        f"y directriz {'alcista' if venta else 'bajista'} ({num(s['linea'])})",
        f"Stop orientativo: {num(s['stop'])} ({s['tipo_stop']})",
        f"Parcial: {num(s['parcial'])}",
        f"Objetivo: {num(s['objetivo'])}"
        + ("" if s["objetivo"] is not None else " (sin nivel claro; mira el semanal)"),
    ]
    if s["rb"]:
        lineas.append(f"Beneficio/riesgo hasta objetivo: {s['rb']:.1f} a 1".replace(".", ","))
    lineas.append("Revisa el gráfico: la entrada la decides tú.")
    return "\n".join(lineas)


def grafico(simbolo, nombre, df, s, ruta):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    t = s["t"]
    ini = max(0, min(s["linea_pts"][0] - 5, t - 120))
    v = df.iloc[ini:t + 1]
    x = np.arange(len(v))
    fig, ax = plt.subplots(figsize=(9, 5.5), dpi=110)
    fig.patch.set_facecolor("#131722")
    ax.set_facecolor("#131722")
    sube = v["Close"].values >= v["Open"].values
    col = np.where(sube, "#26a69a", "#ef5350")
    ax.vlines(x, v["Low"], v["High"], color=col, linewidth=0.8)
    ax.bar(x, np.abs(v["Close"] - v["Open"]).replace(0, 1e-9),
           bottom=np.minimum(v["Open"], v["Close"]), color=col, width=0.6)

    i1, p1, i2, p2, pend = s["linea_pts"]
    xs = np.array([i1, t]) - ini
    ax.plot(xs, [p1, p1 + pend * (t - i1)], color="#2ecc71", linewidth=1.6, label="Directriz")
    ax.scatter([i1 - ini, i2 - ini], [p1, p2], color="#2ecc71", s=18, zorder=5)
    ax.axhline(s["nivel"], color="#e91e63", linewidth=1.4,
               label=("Soporte roto " if s["dir"] == "venta" else "Resistencia rota ") + num(s["nivel"]))
    ax.axhline(s["stop"], color="#ff9800", linestyle="--", linewidth=1, label="Stop " + num(s["stop"]))
    if s["parcial"] is not None:
        ax.axhline(s["parcial"], color="#ffeb3b", linestyle=":", linewidth=1,
                   label="Parcial " + num(s["parcial"]))
    if s["objetivo"] is not None:
        ax.axhline(s["objetivo"], color="#e91e63", linestyle="--", linewidth=1.2,
                   label="Objetivo " + num(s["objetivo"]))
    flecha = "v" if s["dir"] == "venta" else "^"
    y = v["High"].iloc[-1] if s["dir"] == "venta" else v["Low"].iloc[-1]
    ax.scatter([t - ini], [y], marker=flecha, s=120, color="#ff1744" if s["dir"] == "venta" else "#00e676", zorder=6)

    paso = max(1, len(v) // 6)
    ax.set_xticks(x[::paso])
    ax.set_xticklabels([pd.Timestamp(i).tz_convert(ZONA).strftime("%d/%m") for i in v.index[::paso]],
                       color="#b2b5be", fontsize=8)
    ax.tick_params(axis="y", colors="#b2b5be", labelsize=8)
    ax.yaxis.tick_right()
    for sp in ax.spines.values():
        sp.set_color("#2a2e39")
    ax.grid(color="#2a2e39", linewidth=0.5)
    ax.set_title(f"{nombre} · {'Diario' if MARCO == '1d' else '4h'} · {'VENTA' if s['dir'] == 'venta' else 'COMPRA'}",
                 color="white", fontsize=11, loc="left")
    ax.legend(loc="upper left", fontsize=7, facecolor="#1e222d", edgecolor="#2a2e39", labelcolor="white")
    fig.tight_layout()
    fig.savefig(ruta, facecolor=fig.get_facecolor())
    plt.close(fig)
    return ruta


def telegram(texto, foto=None):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    h = pd.Timestamp.now(tz=ZONA).hour
    silencio = "true" if (h >= 23 or h < 7) else "false"     # de noche llega sin sonido
    if not token or not chat:
        print("[sin Telegram configurado]\n" + texto + "\n")
        return
    import requests
    url = f"https://api.telegram.org/bot{token}/"
    if foto:
        with open(foto, "rb") as f:
            r = requests.post(url + "sendPhoto", data={"chat_id": chat, "caption": texto, "parse_mode": "HTML",
                                                         "disable_notification": silencio},
                              files={"photo": f}, timeout=30)
    else:
        r = requests.post(url + "sendMessage", data={"chat_id": chat, "text": texto, "parse_mode": "HTML",
                                                    "disable_notification": silencio}, timeout=30)
    if not r.ok:
        print("Error Telegram:", r.text)


# ---------------------------------------------------------------- datos
def descargar(simbolos, marco=None):
    marco = marco or MARCO
    import yfinance as yf
    datos = {}
    for i in range(0, len(simbolos), 40):
        lote = simbolos[i:i + 40]
        df = yf.download(lote, period=HISTORIAL if marco == "1d" else "200d",
                         interval="1d" if marco == "1d" else "1h", group_by="ticker",
                         auto_adjust=False, threads=True, progress=False)
        for s in lote:
            try:
                d = df[s] if isinstance(df.columns, pd.MultiIndex) else df
                d = d.dropna(how="all")
                if len(d) > 60:
                    datos[s] = d
            except KeyError:
                pass
    return datos


def leer_csv(ruta):
    d = pd.read_csv(ruta, index_col=0, parse_dates=True)
    if d.index.tz is None:
        d.index = d.index.tz_localize("UTC")
    return d


# ---------------------------------------------------------------- modos
def escanear():
    todos = activos.todos()
    datos = descargar(list(todos))
    print(f"Datos descargados: {len(datos)}/{len(todos)} activos")
    estado = json.load(open(ESTADO)) if os.path.exists(ESTADO) else {}
    os.makedirs(SALIDA, exist_ok=True)
    hoy = pd.Timestamp.now(tz=ZONA).strftime("%Y-%m-%d")
    if MARCO == "1d" and estado.get("_ultimo_resumen") == hoy and not os.environ.get("FORZAR"):
        print("El resumen de hoy ya se envió")
        return
    pendientes = []
    for sim, d1h in datos.items():
        try:
            df = velas(d1h, sim)
            if len(df) < 40:
                continue
            for t in range(len(df) - VELAS_A_REVISAR, len(df)):
                for direccion in ("venta", "compra"):
                    s = senal(df, t, direccion)
                    if not s:
                        continue
                    clave = f"{sim}|{direccion}" + ("" if MARCO == "1d" else "|4h")
                    marca = df.index[t].isoformat()
                    if estado.get(clave) == marca:
                        continue      # ya avisado
                    estado[clave] = marca
                    nombre = todos[sim]
                    foto = grafico(sim, nombre, df, s, os.path.join(SALIDA, f"{sim}_{direccion}_{MARCO}.png".replace("^", "")))
                    pendientes.append((mensaje(sim, nombre, df, s), foto))
        except Exception as e:      # un activo raro no debe parar el resto
            print(f"{sim}: error {e}")
    fecha = pd.Timestamp.now(tz=ZONA).strftime("%d/%m/%Y")
    if MARCO == "4h":
        for texto, foto in pendientes:      # 4h: aviso al momento, sin resumen
            telegram(texto, foto)
    elif pendientes:
        telegram(f"☀️ <b>Buenos días. Escáner del {fecha}</b>\n{len(pendientes)} señal(es) en gráfico diario "
                 f"({len(datos)} activos revisados):")
        for texto, foto in pendientes:
            telegram(texto, foto)
    else:
        telegram(f"☀️ Escáner del {fecha}: hoy no hay señales ({len(datos)} activos revisados).")
    if MARCO == "1d":
        estado["_ultimo_resumen"] = hoy
    avisos = len(pendientes)
    if os.environ.get("TELEGRAM_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        json.dump(estado, open(ESTADO, "w"), indent=1, sort_keys=True)
    else:
        print("Telegram sin configurar: no se marcan avisos como enviados")
    print(f"Avisos enviados: {avisos}")


def historico(sim, d1h, nombre=None, enviar=False):
    nombre = nombre or activos.todos().get(sim, sim)
    df = velas(d1h, sim)
    os.makedirs(SALIDA, exist_ok=True)
    encontradas = []
    for t in range(40, len(df)):
        for direccion in ("venta", "compra"):
            s = senal(df, t, direccion)
            if s:
                encontradas.append(s)
                ruta = os.path.join(SALIDA, f"{sim}_{direccion}_{t}.png".replace("^", ""))
                grafico(sim, nombre, df, s, ruta)
                texto = mensaje(sim, nombre, df, s)
                print(texto.replace("<b>", "").replace("</b>", "") + f"\n  gráfico: {ruta}\n")
                if enviar:
                    telegram(texto, ruta)
    print(f"{len(encontradas)} señales en {len(df)} velas ({MARCO})")
    return df, encontradas


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--historico", help="símbolo para ver sus señales pasadas")
    ap.add_argument("--csv", help="datos (diarios o de 1h según --marco) desde un CSV (Open,High,Low,Close)")
    ap.add_argument("--telegram", action="store_true", help="en modo histórico, mandar también a Telegram")
    ap.add_argument("--marco", choices=["1d", "4h"], default="1d", help="diario (1d) o 4 horas (4h)")
    a = ap.parse_args()
    MARCO = a.marco
    if a.historico:
        d = leer_csv(a.csv) if a.csv else descargar([a.historico]).get(a.historico)
        if d is None:
            sys.exit("No hay datos para " + a.historico)
        historico(a.historico, d, enviar=a.telegram)
    else:
        escanear()
