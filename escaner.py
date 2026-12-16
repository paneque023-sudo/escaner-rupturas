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
VENTANA_ZONA = 60       # velas que se miran para encontrar zonas de congestión
TOQUES_SENAL = 3        # el nivel roto tiene que ser una zona clara (3+ toques o velas)
MIN_VELAS_ZONA = 6      # cierres mínimos en una franja (medio ATR) para que sea zona
TOQUES_MIN = 2          # toques mínimos para un nivel normal (doble suelo/techo)
TOL_NIVEL_ATR = 0.5     # dos toques son "el mismo nivel" si distan menos de esto x ATR
VENTANA_RUPTURA = 6     # el precio tuvo que cerrar al otro lado del nivel en las últimas N velas
MAX_ROTURA = {"1d": 20, "4h": 40}   # la directriz tuvo que romperse hace como mucho N velas
MARCO = "1d"            # marco temporal en uso: "1d" (diario) o "4h"
HISTORIAL = "5y"        # historial diario que se descarga (5 años para tener semanal y media 200)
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
    rompió (cerró por encima de) el máximo anterior a ese mínimo, es decir, si cerró
    el rango completo por arriba.
    Devuelve (mínimos válidos, máximos rotos). Los máximos rotos son los niveles
    importantes: al romperse pasan a ser soporte."""
    validos = []
    for i in mins:
        previos = [j for j in maxs if j < i]
        if not previos:
            continue
        # el "máximo anterior" es el techo de todo el rango previo: el más alto desde el
        # último mínimo más bajo que este (no un rebote pequeño dentro del rango)
        rango_medio = float(np.mean(h[max(0, i - 14):i + 1] - l[max(0, i - 14):i + 1]))
        bajos = [j for j in mins if j < i and l[j] < l[i] - rango_medio]   # claramente más bajo
        desde = bajos[-1] if bajos else previos[-1]
        techo = h[desde:i].max() if i > desde else h[previos[-1]]
        if (c[i + 1:t] > techo).any():
            validos.append(i)
    rotos = [j for j in maxs if (c[j + 1:t] > h[j]).any()]
    return validos, rotos


def zonas_congestion(c, t, atr_t):
    """Zonas donde el precio pasó muchas velas (como las que marca Hugo a mano):
    picos del histograma de cierres de las últimas VENTANA_ZONA velas."""
    w = c[max(0, t - VENTANA_ZONA):t]
    if len(w) < 20:
        return []
    ancho = 0.5 * atr_t
    bordes = np.arange(w.min(), w.max() + ancho * 2, ancho)
    n, ed = np.histogram(w, bordes)
    centros = ed[:-1] + ancho / 2
    zonas = []
    for k in range(len(n)):
        izq = n[k - 1] if k > 0 else 0
        der = n[k + 1] if k + 1 < len(n) else 0
        if n[k] >= MIN_VELAS_ZONA and n[k] >= izq and n[k] >= der:
            zonas.append((float(centros[k]), int(n[k])))
    return zonas


def niveles(precios, tol, minimo=None):
    """Agrupa precios de giro cercanos. Devuelve [(nivel, toques)] con 2+ toques."""
    if not precios:
        return []
    p = sorted(precios)
    grupos, actual = [], [p[0]]
    for x in p[1:]:
        if x - actual[0] <= 2 * tol:          # una zona no puede medir más de ~1 ATR
            actual.append(x)
        else:
            grupos.append(actual)
            actual = [x]
    grupos.append(actual)
    return [(float(np.mean(g)), len(g)) for g in grupos if len(g) >= (minimo or TOQUES_MIN)]


def directriz_alcista(low, close, mins, t, atr, altos=None, sep_min=None):
    """Busca la directriz alcista más reciente (dos mínimos crecientes) que el
    precio respetó hasta romperla. Devuelve (i1, p1, i2, p2, pendiente) o None."""
    cands = []
    for b in range(len(mins) - 1, 0, -1):
        i2 = mins[b]
        for a in range(b - 1, -1, -1):
            i1 = mins[a]
            if low[i1] >= low[i2] or i2 - i1 < (sep_min or SEPARACION_MIN):
                continue
            # el primer punto es el mínimo creciente ANTERIOR: no se puede saltar un mínimo
            # válido intermedio que quede claramente por debajo del segundo punto
            if any(i1 < j < i2 and low[j] < low[i2] - 0.5 * atr[i2] for j in mins):
                continue
            pend = (low[i2] - low[i1]) / (i2 - i1)
            if pend < PENDIENTE_MIN_ATR * atr[i2]:
                continue
            linea = low[i1] + pend * (np.arange(i1, t + 1) - i1)
            cierres = close[i1:t + 1]
            margen = 0.15 * atr[i2]
            # bien tirada: entre los dos puntos TODOS los mínimos (mechas) quedan por encima,
            # sin que la línea cruce por medio del precio
            if (low[i1:i2 + 1] < linea[: i2 - i1 + 1] - margen).any():
                continue
            # rotura: la ÚLTIMA vez que el precio cruzó la línea hacia abajo (si antes hubo una
            # rotura falsa y el precio volvió por encima, cuenta la rotura nueva)
            pos = np.arange(i2 + 1, t + 1)
            bajo = cierres[i2 - i1 + 1:] < linea[i2 - i1 + 1:]
            if not bajo.any():
                continue         # aún no rota: no da señal; buscar la que sí se haya roto
            cruces = [k for k in range(len(pos)) if bajo[k] and (k == 0 or not bajo[k - 1])]
            # una rotura anterior que duró o cayó mucho mata la línea (cruzaría el precio por medio);
            # solo se perdonan roturas falsas cortas: hasta 3 velas y menos de 1 ATR por debajo
            falsa_larga = False
            for k0 in cruces[:-1]:
                k1 = k0
                while k1 < len(pos) and bajo[k1]:
                    k1 += 1
                prof = (linea[i2 - i1 + 1 + k0:i2 - i1 + 1 + k1] - cierres[i2 - i1 + 1 + k0:i2 - i1 + 1 + k1]).max()
                if k1 - k0 > 3 or prof > atr[i2]:
                    falsa_larga = True
            if falsa_larga:
                continue
            rotura = int(pos[cruces[-1]])
            # hasta la rotura ningún mínimo (mecha) puede quedar por debajo de la línea:
            # así una directriz más larga solo vale si no se deja mínimos por debajo
            if (low[i2:rotura] < linea[i2 - i1:rotura - i1] - margen).any():
                continue
            if t - rotura > MAX_ROTURA[MARCO]:
                continue         # rota hace demasiado: probar una directriz más larga
            # desde la rotura, el precio no puede haber vuelto con claridad por encima
            if (cierres[rotura - i1 + 1:t - i1 + 1] > linea[rotura - i1 + 1:t - i1 + 1]).any():
                continue
            cands.append((rotura, i2 - i1, (i1, low[i1], i2, low[i2], pend, rotura)))
    if not cands:
        return None
    # si hay varias directrices bien tiradas y rotas, vale la que se acaba de romper
    # (la rotura más reciente); a igualdad, la más larga (la de más arriba/abajo)
    return max(cands, key=lambda x: (x[0], x[1]))[2]


def senal_venta(o, h, l, c, atr, t, comprobar_previas=True, filtrar=True, sep_min=None):
    """¿La vela t da señal de VENTA? Devuelve un dict o None."""
    if t < 30:
        return None
    mins_todos, maxs = pivotes(l, h, t - 1)
    mins, maxs_rotos = estructura(c, h, l, mins_todos, maxs, t)
    d = directriz_alcista(l, c, mins, t, atr, h, sep_min)
    if not d:
        return None
    i1, p1, i2, p2, pend, rotura = d
    linea_t = p1 + pend * (t - i1)
    linea_prev = p1 + pend * (t - 1 - i1)
    if c[t] >= linea_t:
        return None
    if linea_t - c[t] > 3 * atr[t]:
        return None          # la directriz quedó muy lejos: se rompió hace tiempo y ya no cuenta

    tol = TOL_NIVEL_ATR * atr[t]
    # niveles importantes: máximos que se rompieron (ahora soporte) y mínimos válidos
    # + dobles suelos/techos (2 toques) de cualquier giro
    # + zonas de congestión: donde el precio estuvo muchas velas (valen como "toques" = nº de velas)
    lvls = niveles([l[i] for i in mins] + [h[i] for i in maxs_rotos], tol, minimo=1) \
        + zonas_congestion(c, t, atr[t])

    # soporte roto en esta vela: estaba cerrando por encima hace poco y ahora cierra debajo
    rotos = [
        (nv, tq) for nv, tq in lvls
        if tq >= TOQUES_SENAL and c[t] < nv and c[max(0, t - VENTANA_RUPTURA):t].max() > nv
    ]
    if not rotos:
        return None
    # prioridad: el nivel con más toques (la zona más clara); a igualdad, el más cercano
    soporte, toques = max(rotos, key=lambda x: (x[1], -x[0]))

    # solo el momento en que se cumplen LAS DOS condiciones (no repetir en velas siguientes)
    if c[t - 1] < linea_prev and c[t - 1] < soporte:
        return None


    # stop: encima del último retesteo (máximo de giro después de romper la directriz);
    # si no lo hay, encima del máximo de la vela de ruptura y la anterior
    desde = max(t - 20, (rotura if rotura is not None else t) - 2)
    retest = [i for i in pivotes(l, h, t - 1, 2)[1] if desde <= i < t]
    if retest:
        base_stop, tipo_stop = h[retest[-1]], "encima del último retesteo"
    else:
        base_stop, tipo_stop = max(h[t], h[t - 1]), "encima de la vela de ruptura"
    stop = max(base_stop + 0.1 * atr[t], c[t] + 0.5 * atr[t])   # nunca pegado al precio

    # objetivo: el siguiente soporte por debajo
    mins_mayores, maxs_mayores = pivotes(l, h, t - 1, K_MAYOR)
    candidatos_obj = [nv for nv, _ in lvls] + [l[i] for i in mins_mayores] + [h[i] for i in maxs_mayores]
    riesgo = stop - c[t]
    debajo = [nv for nv in candidatos_obj if nv < c[t] - 0.5 * atr[t]]
    # objetivo: el primer nivel que paga al menos RB_MIN veces el riesgo;
    # parcial: el nivel más cercano antes de llegar a él
    lejos = [nv for nv in debajo if c[t] - nv >= RB_MIN * riesgo]
    objetivo = max(lejos) if lejos else None
    cerca = [nv for nv in debajo if objetivo is None or nv > objetivo + 0.3 * atr[t]]
    parcial = max(cerca) if cerca else None

    rb = (c[t] - objetivo) / riesgo if objetivo is not None and riesgo > 0 else None
    if filtrar and rb is not None and rb < RB_MIN:
        return None
    return {
        "dir": "venta", "t": t, "cierre": c[t], "nivel": soporte, "toques": toques,
        "linea": linea_t, "linea_pts": (i1, p1, i2, p2, pend), "rotura_linea": rotura,
        "stop": stop, "tipo_stop": tipo_stop, "parcial": parcial,
        "objetivo": objetivo, "rb": rb,
    }


NOMBRE_MARCO = {"4h": "4h", "1d": "diario", "1w": "semanal"}


def _arrays(df, sgn):
    """Arrays de precios; con sgn=-1 el gráfico se invierte (máximos <-> mínimos)."""
    if sgn == 1:
        return df["Open"].values, df["High"].values, df["Low"].values, df["Close"].values
    return -df["Open"].values, -df["Low"].values, -df["High"].values, -df["Close"].values


def directriz_vigente(low, close, mins, T, atr):
    """Directriz (de mínimos válidos) que el precio sigue respetando: valor actual o None."""
    cands = []
    for b in range(len(mins) - 1, 0, -1):
        i2 = mins[b]
        for a in range(b - 1, -1, -1):
            i1 = mins[a]
            if low[i1] >= low[i2] or i2 - i1 < SEPARACION_MIN:
                continue
            # el primer punto es el mínimo creciente ANTERIOR: no se puede saltar un mínimo
            # válido intermedio que quede claramente por debajo del segundo punto
            if any(i1 < j < i2 and low[j] < low[i2] - 0.5 * atr[i2] for j in mins):
                continue
            pend = (low[i2] - low[i1]) / (i2 - i1)
            if pend < PENDIENTE_MIN_ATR * atr[i2]:
                continue
            linea = low[i1] + pend * (np.arange(i1, T + 1) - i1)
            if (close[i1:T + 1] < linea).any():
                continue
            return float(linea[-1])
    return None


def niveles_fuertes(l, h, T, atr_T):
    """Soportes/resistencias FUERTES: zonas donde el precio giró 3 o más veces, o que han
    funcionado a la vez como techo y como suelo (cambio de papel). No cualquier giro suelto."""
    mt, mx = pivotes(l, h, T - 1, 2)
    puntos = sorted([(l[i], "L") for i in mt] + [(h[i], "H") for i in mx])
    if not puntos:
        return []
    tol = TOL_NIVEL_ATR * atr_T
    grupos, g = [], [puntos[0]]
    for p in puntos[1:]:
        if p[0] - g[0][0] <= 2 * tol:
            g.append(p)
        else:
            grupos.append(g)
            g = [p]
    grupos.append(g)
    return [(float(np.mean([x for x, _ in gg])), len(gg)) for gg in grupos
            if len(gg) >= 3 or len({t for _, t in gg}) == 2]


def objetivos_rosas(df, t, direccion, superior, stop, marco_sup):
    """Niveles de salida (los rosas de Hugo): media 200 del gráfico de la señal y del superior,
    soportes/resistencias y directriz vigente del gráfico superior. Devuelve [(precio, etiqueta)]
    del más cercano al más lejano, en la dirección de la operación."""
    sgn = 1 if direccion == "venta" else -1
    cierre = sgn * df["Close"].values[t]
    atr_t = calc_atr(df).values[t]
    cand = []
    m200 = df["Close"].rolling(200).mean().values[t]
    if m200 == m200:
        cand.append((sgn * m200, f"media 200 ({NOMBRE_MARCO[MARCO]})"))
    if superior is not None and len(superior) > 30:
        sup = superior[superior.index <= df.index[t]]
        if len(sup) > 30:
            n = NOMBRE_MARCO[marco_sup]
            m200s = sup["Close"].rolling(200).mean().values[-1]
            if m200s == m200s:
                cand.append((sgn * m200s, f"media 200 ({n})"))
            o, h, l, c = _arrays(sup, sgn)
            atr = calc_atr(sup).values
            T = len(sup) - 1
            for nv, tq in niveles_fuertes(l, h, T, atr[T]):
                cand.append((nv, f"{'soporte' if sgn == 1 else 'resistencia'} fuerte {n} ({tq} toques)"))
            mt, mx = pivotes(l, h, T - 1, K_MAYOR)          # directriz de giros grandes
            mv, _ = estructura(c, h, l, mt, mx, T + 1)
            d = directriz_vigente(l, c, mv, T, atr)
            if d is not None:
                cand.append((d, f"directriz {n}"))
    # solo los que quedan por delante, del más cercano al más lejano, juntando los casi iguales
    cand = sorted([x for x in cand if x[0] < cierre - 0.5 * atr_t], key=lambda x: -x[0])
    unidos = []
    for p, e in cand:
        if unidos and abs(unidos[-1][0] - p) <= 0.004 * abs(p):
            if e not in unidos[-1][1]:
                unidos[-1] = (unidos[-1][0], unidos[-1][1] + " + " + e)
        else:
            unidos.append((p, e))
    return [(sgn * p, e) for p, e in unidos]


def senal(df, t, direccion, superior=None, marco_sup=None, comprobar_previas=True):
    """Señal de venta tal cual; la de compra es la misma regla con el gráfico invertido.
    Con `superior` (velas del marco mayor), los objetivos salen de los niveles rosas.
    No repite el mismo nivel si ya dio señal (válida) hace poco; sí avisa si rompe el siguiente."""
    s = _senal_completa(df, t, direccion, superior, marco_sup)
    if not s or not comprobar_previas:
        return s
    atr_t = calc_atr(df).values[t]
    sgn = 1 if direccion == "venta" else -1
    cierres = sgn * df["Close"].values
    for k in range(max(t - MAX_ROTURA[MARCO], 40), t):
        previa = _senal_completa(df, k, direccion, superior, marco_sup)
        # mismo nivel y el precio no ha vuelto claramente (1 ATR) al otro lado desde entonces -> repetida
        if previa and abs(previa["nivel"] - s["nivel"]) < atr_t \
                and cierres[k + 1:t].max(initial=-np.inf) <= sgn * s["nivel"] + atr_t:
            return None
    return s


def _senal_completa(df, t, direccion, superior=None, marco_sup=None):
    s = _senal_base(df, t, direccion, filtrar=superior is None)
    if not s or superior is None:
        return s
    sgn = 1 if direccion == "venta" else -1
    objs = objetivos_rosas(df, t, direccion, superior, s["stop"], marco_sup)
    riesgo = sgn * (s["stop"] - s["cierre"])
    s["objetivos"], s["objetivo"], s["rb"], s["parcial"] = objs[:3], None, None, None
    if objs:
        s["parcial"] = objs[0][0]
        for p, e in objs:
            rb = sgn * (s["cierre"] - p) / riesgo if riesgo > 0 else None
            if rb is not None and rb >= RB_MIN:
                s["objetivo"], s["rb"] = p, rb
                if (p, e) not in s["objetivos"]:
                    s["objetivos"].append((p, e))
                break
        if s["objetivo"] is None:
            return None          # ningún nivel rosa paga 1,5 veces el riesgo
    return s


DIAS_SEPARACION = {"1d": 14, "4h": 5}   # días mínimos entre los dos puntos de una directriz


def _sep_velas(df):
    """Velas mínimas entre los dos puntos: los días de arriba pasados a velas de este activo
    (un mercado de 24 h tiene 6 velas de 4 h al día; una acción, 2)."""
    dias = max(1.0, (df.index[-1] - df.index[0]).total_seconds() / 86400)
    por_dia = len(df) / dias
    return max(SEPARACION_MIN, int(round(DIAS_SEPARACION[MARCO] * por_dia)))


def _senal_base(df, t, direccion, filtrar=True):
    atr = calc_atr(df).values
    sep = _sep_velas(df)
    if direccion == "venta":
        s = senal_venta(df["Open"].values, df["High"].values, df["Low"].values,
                        df["Close"].values, atr, t, filtrar=filtrar, sep_min=sep)
        return s
    # espejo: los máximos pasan a ser mínimos
    s = senal_venta(-df["Open"].values, -df["Low"].values, -df["High"].values,
                    -df["Close"].values, atr, t, filtrar=filtrar, sep_min=sep)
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


# ---------------------------------------------------------------- cruce con el escáner de opciones
REGISTRO_OPCIONES = os.path.join(CARPETA, "opciones", "registro_senales.csv")
EQUIVALENTE_OPCIONES = {   # índices y futuros -> ETF con opciones que mide el escáner de opciones
    "^GSPC": "SPY", "^NDX": "QQQ", "^DJI": "DIA", "^RUT": "IWM",
    "GC=F": "GLD", "SI=F": "SLV", "CL=F": "USO", "BZ=F": "USO", "NG=F": "UNG", "HG=F": "CPER",
}


def cruce_opciones(simbolo, direccion, cierre):
    """Línea extra si el escáner de opciones (últimos 4 días) dice algo de este activo."""
    try:
        reg = pd.read_csv(REGISTRO_OPCIONES)
    except Exception:
        return None
    clave = EQUIVALENTE_OPCIONES.get(simbolo, activos.DIVISAS.get(simbolo, simbolo))
    reg = reg[reg["ticker"] == clave]
    if reg.empty:
        return None
    f = reg.sort_values("fecha").iloc[-1]
    if (pd.Timestamp.now() - pd.Timestamp(f["fecha"])).days > 4:
        return None
    sesgo = str(f.get("sesgo_flujo", "")).lower()
    alc, baj = "alcista" in sesgo, ("bajista" in sesgo or "cobertura" in sesgo)
    zona = f.get("zona_flujo")
    if pd.notna(zona) and not (alc or baj) and pd.notna(f.get("precio")):
        alc, baj = zona > f["precio"], zona < f["precio"]
    if "/" in str(clave):
        veredicto = "contexto (posicionamiento y carry, no flujo de opciones)"
    elif alc == baj:
        veredicto = "neutral"
    elif (direccion == "venta") == baj:
        veredicto = "✅ A FAVOR"
    else:
        veredicto = "⚠️ EN CONTRA"
    extra = f" · dinero nuevo en {zona:g}" if pd.notna(zona) else ""
    nombre = f" ({clave})" if clave != simbolo else ""
    return (f"🔗 Opciones{nombre}, {pd.Timestamp(f['fecha']).strftime('%d/%m')}: "
            f"{f.get('sesgo_flujo', '—')}{extra} → {veredicto}")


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
    ]
    if s.get("objetivos"):
        lineas.append("Objetivos 🩷 (del más cercano al más lejano):")
        for i, (p, e) in enumerate(s["objetivos"], 1):
            marca = ""
            if s["objetivo"] is not None and p == s["objetivo"]:
                marca = f"  ← {s['rb']:.1f} a 1".replace(".", ",")
            lineas.append(f"  {i}) {num(p)} · {e}{marca}")
    else:
        lineas += [f"Parcial: {num(s['parcial'])}",
                   f"Objetivo: {num(s['objetivo'])}"
                   + ("" if s["objetivo"] is not None else " (sin nivel claro; mira el semanal)")]
        if s["rb"]:
            lineas.append(f"Beneficio/riesgo hasta objetivo: {s['rb']:.1f} a 1".replace(".", ","))
    cruce = cruce_opciones(simbolo, s["dir"], s["cierre"])
    if cruce:
        lineas.append(cruce)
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
    if s.get("objetivos"):
        for i, (p, e) in enumerate(s["objetivos"], 1):
            ax.axhline(p, color="#ff80ab", linestyle="--", linewidth=1.1,
                       label=f"Obj. {i}: {num(p)} ({e})")
    elif s["parcial"] is not None:
        ax.axhline(s["parcial"], color="#ffeb3b", linestyle=":", linewidth=1,
                   label="Parcial " + num(s["parcial"]))
    if s["objetivo"] is not None and not s.get("objetivos"):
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
    d = pd.read_csv(ruta, index_col=0)
    d.index = pd.to_datetime(d.index, utc=True)
    if d.index.tz is None:
        d.index = d.index.tz_localize("UTC")
    return d


# ---------------------------------------------------------------- modos
def marco_superior(sim, dato_senal, diarios=None):
    """Velas del marco mayor: diario para señales de 4h, semanal para señales diarias."""
    if MARCO == "4h":
        d = (diarios or {}).get(sim)
        return (velas_diarias(d), "1d") if d is not None else (None, None)
    dd = velas_diarias(dato_senal)
    sem = dd.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    return sem.iloc[:-1] if len(sem) else sem, "1w"      # sin la semana en curso


# ---------------------------------------------------------------- retesteo (segunda entrada, la buena)
VELAS_RETEST = {"1d": 10, "4h": 20}     # cuánto tiempo se vigila el retesteo tras la rotura


def pendiente_de(sim, s, df):
    """Lo que hay que recordar de una señal para vigilar su retesteo."""
    return {"sim": sim, "dir": s["dir"], "marco": MARCO, "nivel": float(s["nivel"]),
            "desde": df.index[s["t"]].isoformat(), "stop_orig": float(s["stop"]),
            "objetivos": [[float(p), e] for p, e in (s.get("objetivos") or [])]
            or ([[float(s["objetivo"]), "objetivo"]] if s.get("objetivo") is not None else [])}


def buscar_retesteo(df, p, t):
    """¿La vela t es el retesteo de la señal p? Vuelve a la zona rota y la rechaza (cierra al otro lado).
    Devuelve dict, 'fin' si la señal ya no vale (ruptura fallida, objetivo alcanzado o caducada), o None."""
    sgn = 1 if p["dir"] == "venta" else -1
    idx = df.index
    desde = pd.Timestamp(p["desde"])
    pos = [i for i in range(len(df)) if idx[i] > desde]
    if not pos or t < pos[0]:
        return None
    n = t - pos[0] + 1
    if n > VELAS_RETEST[p["marco"]]:
        return "fin"
    o, h, l, c = _arrays(df, sgn)
    atr = calc_atr(df).values
    nivel = sgn * p["nivel"]
    objs = [(sgn * q, e) for q, e in p["objetivos"]]
    if c[t] > nivel + 0.5 * atr[t]:
        return "fin"                                   # volvió por encima con fuerza: ruptura fallida
    if objs and l[t] <= objs[0][0]:
        return "fin"                                   # ya llegó al primer objetivo sin retestear
    se_alejo = n >= 2 and l[pos[0]:t].min() <= nivel - 0.5 * atr[t]   # primero se fue, luego volvió
    toca = h[t] >= nivel - 0.25 * atr[t]               # sube hasta la zona rota (o casi)
    rechaza = c[t] < nivel and c[t] < o[t]             # y cierra por debajo, con vela bajista
    if not (se_alejo and toca and rechaza):
        return None
    stop = max(h[t], nivel) + 0.25 * atr[t]            # por encima de la mecha y de la zona
    riesgo = stop - c[t]
    elegido = None
    for q, e in objs:
        rb = (c[t] - q) / riesgo if riesgo > 0 else 0
        if rb >= RB_MIN:
            elegido = (q, e, rb)
            break
    if elegido is None:
        return None
    return {"t": t, "cierre": sgn * c[t], "stop": sgn * stop, "objetivo": sgn * elegido[0],
            "etiqueta": elegido[1], "rb": elegido[2], "nivel": p["nivel"], "dir": p["dir"]}


def mensaje_retesteo(simbolo, nombre, df, r):
    venta = r["dir"] == "venta"
    t0 = df.index[r["t"]]
    cuando = (f"vela DIARIA del {pd.Timestamp(t0).strftime('%d/%m/%Y')}" if MARCO == "1d"
              else f"vela de 4H (inicio {hora_local(t0)}, hora España)")
    lineas = [
        f"🔁 <b>RETESTEO</b> {'VENTA' if venta else 'COMPRA'} — <b>{nombre}</b> ({simbolo})",
        f"Vuelve a la zona rota de {num(r['nivel'])} y la rechaza ({cuando})",
        f"Cierre: <b>{num(r['cierre'])}</b>",
        f"Stop corto: {num(r['stop'])} ({'encima' if venta else 'debajo'} de la mecha del retesteo)",
        f"Objetivo: {num(r['objetivo'])} · {r['etiqueta']} ← " + f"{r['rb']:.1f}".replace(".", ",") + " a 1",
    ]
    cruce = cruce_opciones(simbolo, r["dir"], r["cierre"])
    if cruce:
        lineas.append(cruce)
    lineas.append("Esta es la entrada con mejor relación: revisa el gráfico y decide tú.")
    return "\n".join(lineas)


def grafico_retesteo(simbolo, nombre, df, r, ruta):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    t = r["t"]
    v = df.iloc[max(0, t - 80):t + 1]
    x = np.arange(len(v))
    fig, ax = plt.subplots(figsize=(9, 5.5), dpi=110)
    fig.patch.set_facecolor("#131722")
    ax.set_facecolor("#131722")
    col = np.where(v["Close"].values >= v["Open"].values, "#26a69a", "#ef5350")
    ax.vlines(x, v["Low"], v["High"], color=col, linewidth=0.8)
    ax.bar(x, np.abs(v["Close"] - v["Open"]).replace(0, 1e-9), bottom=np.minimum(v["Open"], v["Close"]),
           color=col, width=0.6)
    ax.axhline(r["nivel"], color="#2ecc71", linewidth=1.4, label="Zona rota " + num(r["nivel"]))
    ax.axhline(r["stop"], color="#ff9800", linestyle="--", linewidth=1, label="Stop " + num(r["stop"]))
    ax.axhline(r["objetivo"], color="#ff80ab", linestyle="--", linewidth=1.1,
               label=f"Objetivo {num(r['objetivo'])} ({r['etiqueta']})")
    venta = r["dir"] == "venta"
    ax.scatter([len(v) - 1], [v["High"].iloc[-1] if venta else v["Low"].iloc[-1]],
               marker="v" if venta else "^", s=120, color="#ff1744" if venta else "#00e676", zorder=6)
    paso = max(1, len(v) // 6)
    ax.set_xticks(x[::paso])
    ax.set_xticklabels([pd.Timestamp(i).tz_convert(ZONA).strftime("%d/%m") for i in v.index[::paso]],
                       color="#b2b5be", fontsize=8)
    ax.tick_params(axis="y", colors="#b2b5be", labelsize=8)
    ax.yaxis.tick_right()
    for sp in ax.spines.values():
        sp.set_color("#2a2e39")
    ax.grid(color="#2a2e39", linewidth=0.5)
    ax.set_title(f"{nombre} · {NOMBRE_MARCO[MARCO]} · RETESTEO {'VENTA' if venta else 'COMPRA'}",
                 color="white", fontsize=11, loc="left")
    ax.legend(loc="upper left", fontsize=7, facecolor="#1e222d", edgecolor="#2a2e39", labelcolor="white")
    fig.tight_layout()
    fig.savefig(ruta, facecolor=fig.get_facecolor())
    plt.close(fig)
    return ruta


def escanear():
    todos = activos.todos()
    datos = descargar(list(todos))
    diarios = descargar(list(datos), "1d") if MARCO == "4h" else None
    print(f"Datos descargados: {len(datos)}/{len(todos)} activos")
    estado = json.load(open(ESTADO)) if os.path.exists(ESTADO) else {}
    os.makedirs(SALIDA, exist_ok=True)
    hoy = pd.Timestamp.now(tz=ZONA).strftime("%Y-%m-%d")
    if MARCO == "1d" and estado.get("_ultimo_resumen") == hoy and not os.environ.get("FORZAR"):
        print("El resumen de hoy ya se envió")
        return
    pendientes = []
    vigilar = estado.get("_retest", [])
    sigue = [p for p in vigilar if p["marco"] != MARCO]     # los del otro marco no se tocan
    for sim, d1h in datos.items():
        try:
            df = velas(d1h, sim)
            if len(df) < 40:
                continue
            # 1) retesteos de señales anteriores
            for p in [p for p in vigilar if p["marco"] == MARCO and p["sim"] == sim]:
                resultado = None
                for t in range(len(df) - VELAS_A_REVISAR, len(df)):
                    resultado = buscar_retesteo(df, p, t)
                    if resultado:
                        break
                if isinstance(resultado, dict):
                    nombre = todos[sim]
                    foto = grafico_retesteo(sim, nombre, df, resultado,
                                            os.path.join(SALIDA, f"{sim}_retest_{MARCO}.png".replace("^", "")))
                    pendientes.append((mensaje_retesteo(sim, nombre, df, resultado), foto))
                elif resultado is None:
                    sigue.append(p)                      # se sigue vigilando
            sup, msup = marco_superior(sim, d1h, diarios)
            for t in range(len(df) - VELAS_A_REVISAR, len(df)):
                for direccion in ("venta", "compra"):
                    s = senal(df, t, direccion, sup, msup)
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
                    sigue.append(pendiente_de(sim, s, df))      # vigilar su retesteo
        except Exception as e:      # un activo raro no debe parar el resto
            print(f"{sim}: error {e}")
            sigue += [p for p in vigilar if p["marco"] == MARCO and p["sim"] == sim and p not in sigue]
    estado["_retest"] = sigue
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


def historico(sim, d1h, nombre=None, enviar=False, diario=None):
    nombre = nombre or activos.todos().get(sim, sim)
    df = velas(d1h, sim)
    sup, msup = marco_superior(sim, d1h, {sim: diario} if diario is not None else None)
    os.makedirs(SALIDA, exist_ok=True)
    encontradas = []
    for t in range(40, len(df)):
        for direccion in ("venta", "compra"):
            s = senal(df, t, direccion, sup, msup)
            if s:
                encontradas.append(s)
                ruta = os.path.join(SALIDA, f"{sim}_{direccion}_{t}.png".replace("^", ""))
                grafico(sim, nombre, df, s, ruta)
                texto = mensaje(sim, nombre, df, s)
                print(texto.replace("<b>", "").replace("</b>", "") + f"\n  gráfico: {ruta}\n")
                if enviar:
                    telegram(texto, ruta)
                p = pendiente_de(sim, s, df)
                for k in range(t + 1, len(df)):
                    r = buscar_retesteo(df, p, k)
                    if r == "fin":
                        break
                    if r:
                        rr = os.path.join(SALIDA, f"{sim}_retest_{k}.png".replace("^", ""))
                        grafico_retesteo(sim, nombre, df, r, rr)
                        tr = mensaje_retesteo(sim, nombre, df, r)
                        print(tr.replace("<b>", "").replace("</b>", "") + f"\n  gráfico: {rr}\n")
                        if enviar:
                            telegram(tr, rr)
                        break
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
        diario = descargar([a.historico], "1d").get(a.historico) if (MARCO == "4h" and not a.csv) else None
        historico(a.historico, d, enviar=a.telegram, diario=diario)
    else:
        escanear()
