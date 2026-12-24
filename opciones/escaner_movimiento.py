#!/usr/bin/env python3
"""
Escáner de activos con probabilidad de movimiento fuerte a medio plazo (1-3 meses).

Combina cinco señales por activo:
  1. Compresión de volatilidad  -> ATR y ancho de Bollinger en percentiles bajos de 1 año
  2. Volatilidad barata         -> IV Rank propio (histórico que guarda el script) o IV frente a RV
  3. Flujo de opciones          -> contratos OTM con volumen > open interest, DTE 45-120
  4. Catalizador con fecha      -> próximos resultados entre 7 y 60 días
  5. Posicionamiento            -> short interest alto (% del float)

Resultado: CSV (y Excel opcional) ordenado por puntuación, top 10 por Telegram
(variables TELEGRAM_TOKEN y TELEGRAM_CHAT_ID) y registro de todas las señales en
registro_senales.csv para comprobar más adelante si funcionan.
Se ejecuta solo en GitHub Actions de lunes a viernes, una vez al día a partir de las 8:00 (hora de España).

Uso:
  pip install yfinance pandas numpy requests openpyxl
  python escaner_movimiento.py                      # universo por defecto
  python escaner_movimiento.py --universo mis_tickers.txt --excel
  TELEGRAM_TOKEN=... TELEGRAM_CHAT_ID=... python escaner_movimiento.py
  python escaner_movimiento.py --divisas            # pares de divisas

Modo divisas: compresión de volatilidad, posicionamiento de especuladores (informe COT
de la CFTC, gratis y semanal), carry (diferencial de tipos oficiales leído de
bancos_centrales.csv, que hay que actualizar tras cada reunión) y días hasta la
próxima reunión de cada banco central.

Importante: yfinance no da IV histórica. El IV Rank se construye guardando cada día
la IV a ~30 días en historial_iv.csv; necesita al menos 20 días para empezar a usarse.
Hasta entonces se compara IV con la volatilidad realizada (RV20).

Herramienta educativa. No es asesoramiento financiero.
"""

import argparse
import math
import os
import sys
import time
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

UNIVERSO_DEFECTO = [
    # Índices y sectores
    "SPY", "QQQ", "IWM", "DIA", "XLE", "XLF", "XLK", "XLV", "XBI", "SMH", "ARKK", "KRE",
    # Materias primas, bonos, divisas
    "GLD", "SLV", "USO", "UNG", "CPER", "TLT", "FXI", "EWZ",
    # Grandes compañías
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AMD", "NFLX", "AVGO",
    "JPM", "BAC", "XOM", "CVX", "BA", "DIS", "INTC", "PYPL", "UBER", "SHOP",
    # Alta beta / temáticos
    "PLTR", "COIN", "MSTR", "SOFI", "RIVN", "SNOW", "CRWD", "MRNA", "RBLX", "SMCI",
]

CONFIG = {
    "dte_iv_objetivo": 30,       # vencimiento usado para medir la IV "a 30 días"
    "dte_flujo_min": 45,         # flujo de medio plazo
    "dte_flujo_max": 120,
    "max_vencimientos_flujo": 4,  # limita llamadas a Yahoo
    "vol_min_contrato": 300,     # volumen mínimo de un contrato para contar
    "ratio_vol_oi_min": 1.0,     # volumen > OI * ratio
    "catalizador_min": 7,        # días hasta resultados
    "catalizador_max": 60,
    "dias_min_iv_rank": 20,      # días de histórico propio para usar IV Rank
    "pausa_seg": 1.0,            # pausa entre tickers para no saturar Yahoo
}

HISTORIAL_IV = "historial_iv.csv"


# ----------------------------------------------------------------------------
# Cálculos (funciones puras, testeables sin conexión)
# ----------------------------------------------------------------------------

def percentil_actual(serie: pd.Series, ventana: int = 252):
    """Percentil (0-100) del último valor dentro de la ventana. None si hay pocos datos."""
    s = serie.dropna().tail(ventana)
    if len(s) < 60:
        return None
    return float((s < s.iloc[-1]).mean() * 100)


def indicadores_precio(hist: pd.DataFrame) -> dict:
    h = hist.dropna(subset=["Close", "High", "Low"])
    c, hi, lo = h["Close"], h["High"], h["Low"]

    tr = pd.concat([hi - lo, (hi - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
    atr_rel = tr.rolling(14).mean() / c

    media = c.rolling(20).mean()
    desv = c.rolling(20).std()
    ancho_bb = (4 * desv) / media

    rendimientos = np.log(c / c.shift())
    rv20 = rendimientos.rolling(20).std() * math.sqrt(252)

    rango20 = (hi.rolling(20).max() - lo.rolling(20).min()) / c

    return {
        "precio": round(float(c.iloc[-1]), 2),
        "atr_pctl": percentil_actual(atr_rel),
        "bb_pctl": percentil_actual(ancho_bb),
        "rango20_pct": round(float(rango20.iloc[-1] * 100), 1),
        "rv20": round(float(rv20.iloc[-1]), 4) if pd.notna(rv20.iloc[-1]) else None,
    }


def _precio_bs(tipo: str, spot: float, strike: float, t: float, sigma: float) -> float:
    """Black-Scholes sin tipos ni dividendos (al promediar call y put, el error casi se anula)."""
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    d1 = (math.log(spot / strike) + 0.5 * sigma ** 2 * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    if tipo == "call":
        return spot * n(d1) - strike * n(d2)
    return strike * n(-d2) - spot * n(-d1)


def iv_desde_precio(tipo: str, spot: float, strike: float, dte: int, prima: float):
    """Volatilidad implícita que corresponde a una prima (bisección). None si no tiene sentido."""
    if not (prima and prima > 0 and dte > 0 and spot > 0 and strike > 0):
        return None
    t, lo, hi = dte / 365, 0.01, 5.0
    if not _precio_bs(tipo, spot, strike, t, lo) < prima < _precio_bs(tipo, spot, strike, t, hi):
        return None
    for _ in range(60):
        m = (lo + hi) / 2
        if _precio_bs(tipo, spot, strike, t, m) < prima:
            lo = m
        else:
            hi = m
    return (lo + hi) / 2


def iv_atm(calls: pd.DataFrame, puts: pd.DataFrame, spot: float, dte: int):
    """Media de la IV de los 2 strikes más cercanos al precio en calls y puts.
    Con el mercado cerrado Yahoo da bid/ask a cero y una IV falsa (0-3 %): entonces se calcula
    a partir del último precio negociado, si es de los últimos 5 días."""
    medias = []
    for tipo, df in (("call", calls), ("put", puts)):
        if df is None or df.empty:
            continue
        valores = []
        d = df.assign(dist=(df["strike"] - spot).abs()).nsmallest(2, "dist")
        for _, f in d.iterrows():
            bid, ask, iv = f.get("bid"), f.get("ask"), f.get("impliedVolatility")
            if pd.notna(bid) and pd.notna(ask) and bid > 0 and ask > 0 and pd.notna(iv) and 0.05 <= iv < 5:
                valores.append(float(iv))
                continue
            ultimo = pd.to_datetime(f.get("lastTradeDate"), utc=True, errors="coerce")
            if pd.isna(ultimo) or (pd.Timestamp.now(tz="UTC") - ultimo).days > 5:
                continue
            iv = iv_desde_precio(tipo, spot, float(f["strike"]), dte, f.get("lastPrice"))
            if iv and 0.03 <= iv < 5:
                valores.append(iv)
        if valores:
            medias.append(float(np.mean(valores)))
    return round(float(np.mean(medias)), 4) if medias else None


def flujo_inusual(df: pd.DataFrame, tipo: str, spot: float, dte: int, venc: str, cfg=CONFIG) -> list:
    """Contratos OTM con volumen > OI (posicionamiento nuevo probable)."""
    if df is None or df.empty:
        return []
    d = df.copy()
    d["volume"] = pd.to_numeric(d.get("volume"), errors="coerce").fillna(0)
    d["openInterest"] = pd.to_numeric(d.get("openInterest"), errors="coerce").fillna(0)
    otm = d["strike"] > spot if tipo == "call" else d["strike"] < spot
    filtro = otm & (d["volume"] >= cfg["vol_min_contrato"]) & (d["volume"] > d["openInterest"] * cfg["ratio_vol_oi_min"])
    salida = []
    for _, f in d[filtro].iterrows():
        bid, ask = f.get("bid", 0) or 0, f.get("ask", 0) or 0
        medio = (bid + ask) / 2 if bid > 0 and ask > 0 else (f.get("lastPrice", 0) or 0)
        salida.append({
            "tipo": tipo, "strike": float(f["strike"]), "vencimiento": venc, "dte": dte,
            "volumen": int(f["volume"]), "oi": int(f["openInterest"]),
            "prima_usd": round(float(f["volume"] * medio * 100)),
        })
    return salida


def niveles_opciones(inusuales: list, cadenas: list, spot: float) -> dict:
    """Precio al que apunta el dinero de las opciones.
    - Zona del flujo: strike del lado dominante (calls o puts) donde entró más prima nueva.
    - Muros de OI: strikes con más contratos abiertos por encima (calls) y por debajo (puts)
      del precio en los vencimientos de medio plazo; suelen actuar de imán o de freno."""
    out = {"zona_flujo": None, "zona_flujo_pct": None, "zona_flujo_txt": None,
           "muro_calls": None, "muro_puts": None}
    if inusuales:
        pc = sum(x["prima_usd"] for x in inusuales if x["tipo"] == "call")
        pp = sum(x["prima_usd"] for x in inusuales if x["tipo"] == "put")
        lado = "call" if pc >= pp else "put"
        porstrike = {}
        for x in inusuales:
            if x["tipo"] == lado:
                k = (x["strike"], x["vencimiento"])
                porstrike[k] = porstrike.get(k, 0) + x["prima_usd"]
        if porstrike:
            (strike, venc), prima = max(porstrike.items(), key=lambda kv: kv[1])
            out["zona_flujo"] = strike
            out["zona_flujo_pct"] = round((strike / spot - 1) * 100, 1)
            out["zona_flujo_txt"] = (f"{lado.upper()} {strike:g} vence {venc} "
                                     f"({out['zona_flujo_pct']:+.1f}% desde {spot:g}, ~{prima / 1e6:.2f} M$)")
    oi_c, oi_p = {}, {}
    for _, ch in cadenas:
        for df, dest, cond in ((ch.calls, oi_c, lambda k: k > spot), (ch.puts, oi_p, lambda k: k < spot)):
            if df is None or df.empty:
                continue
            oi = pd.to_numeric(df.get("openInterest"), errors="coerce").fillna(0)
            for k, n in zip(df["strike"], oi):
                if cond(k):
                    dest[float(k)] = dest.get(float(k), 0) + int(n)
    if oi_c:
        out["muro_calls"] = max(oi_c, key=oi_c.get)
    if oi_p:
        out["muro_puts"] = max(oi_p, key=oi_p.get)
    return out


def iv_rank_propio(historial: pd.DataFrame, ticker: str, iv_hoy, minimo_dias: int):
    if iv_hoy is None or historial.empty:
        return None, 0
    s = historial.loc[historial["ticker"] == ticker, "iv30"].dropna().tail(252)
    n = len(s)
    if n < minimo_dias:
        return None, n
    lo, hi = s.min(), s.max()
    if hi - lo < 1e-9:
        return None, n
    return round(float((iv_hoy - lo) / (hi - lo) * 100), 1), n


def puntuar(r: dict, cfg=CONFIG) -> dict:
    """Puntuación 0-100 y motivos legibles."""
    pts, motivos = 0.0, []

    # 1. Compresión (máx. 35)
    comp = [x for x in (r.get("atr_pctl"), r.get("bb_pctl")) if x is not None]
    if comp:
        c = float(np.mean(comp))
        pts += 35 * max(0.0, (50 - c) / 50)
        if c <= 20:
            motivos.append(f"Volatilidad comprimida (percentil {c:.0f} del año)")

    # 2. Volatilidad implícita barata (máx. 20)
    ivr, iv, rv = r.get("iv_rank"), r.get("iv30"), r.get("rv20")
    if ivr is not None:
        pts += 20 * max(0.0, (50 - ivr) / 50)
        if ivr <= 25:
            motivos.append(f"IV Rank bajo ({ivr:.0f})")
    elif iv and rv:
        ratio = iv / rv
        if ratio <= 1.0:
            pts += 15
            motivos.append(f"IV ({iv:.0%}) por debajo de la RV ({rv:.0%})")
        elif ratio <= 1.15:
            pts += 8

    # 3. Flujo de opciones medio plazo (máx. 25): 50k$ -> 0 pts, 5M$ -> 25 pts
    prima = (r.get("prima_calls") or 0) + (r.get("prima_puts") or 0)
    if prima > 50_000:
        pts += 25 * min(1.0, math.log10(prima / 50_000) / 2)
        motivos.append(f"Flujo inusual {r.get('n_contratos_inusuales', 0)} contratos, ~{prima/1e6:.2f} M$ de prima")

    # 4. Catalizador (máx. 15)
    dias = r.get("dias_resultados")
    if dias is not None and cfg["catalizador_min"] <= dias <= cfg["catalizador_max"]:
        pts += 15
        motivos.append(f"Resultados en {dias} días")

    # 5. Short interest (máx. 5)
    si = r.get("short_float_pct")
    if si is not None:
        if si >= 15:
            pts += 5
            motivos.append(f"Short interest alto ({si:.0f}% del float)")
        elif si >= 8:
            pts += 2

    # Sesgo del flujo (no es una predicción: las puts pueden ser coberturas)
    pc, pp = r.get("prima_calls") or 0, r.get("prima_puts") or 0
    if pc + pp < 50_000:
        sesgo = "sin flujo relevante"
    elif pc > 2 * pp:
        sesgo = "flujo alcista (calls)"
    elif pp > 2 * pc:
        sesgo = "flujo bajista o cobertura (puts)"
    else:
        sesgo = "flujo mixto"

    r["puntuacion"] = round(pts, 1)
    r["motivos"] = " | ".join(motivos) if motivos else "-"
    r["sesgo_flujo"] = sesgo
    return r


# ----------------------------------------------------------------------------
# Descarga de datos (yfinance)
# ----------------------------------------------------------------------------

def dias_hasta_resultados(t) -> int | None:
    hoy = date.today()
    fechas = []
    try:
        cal = t.calendar
        if isinstance(cal, dict):
            v = cal.get("Earnings Date") or []
            fechas += v if isinstance(v, list) else [v]
        elif isinstance(cal, pd.DataFrame) and "Earnings Date" in cal.index:
            fechas += list(cal.loc["Earnings Date"].values)
    except Exception:
        pass
    futuras = []
    for f in fechas:
        try:
            d = pd.Timestamp(f).date()
            if d >= hoy:
                futuras.append(d)
        except Exception:
            continue
    return (min(futuras) - hoy).days if futuras else None


def analizar_ticker(yf, ticker: str, historial: pd.DataFrame, cfg=CONFIG) -> dict:
    t = yf.Ticker(ticker)
    hist = t.history(period="1y", interval="1d", auto_adjust=False)
    if hist is None or len(hist) < 80:
        raise ValueError("histórico de precios insuficiente")

    r = {"ticker": ticker, **indicadores_precio(hist)}
    spot = r["precio"]

    # Info básica (tipo de activo y short interest)
    try:
        info = t.info or {}
    except Exception:
        info = {}
    r["tipo_activo"] = info.get("quoteType", "")
    sf = info.get("shortPercentOfFloat")
    r["short_float_pct"] = round(sf * 100, 1) if isinstance(sf, (int, float)) else None

    # Opciones
    hoy = date.today()
    vencs = []
    for v in (t.options or []):
        try:
            vencs.append((v, (datetime.strptime(v, "%Y-%m-%d").date() - hoy).days))
        except ValueError:
            continue

    r["iv30"] = None
    if vencs:
        v_iv, dte_iv = min(vencs, key=lambda x: abs(x[1] - cfg["dte_iv_objetivo"]))
        ch = t.option_chain(v_iv)
        r["iv30"] = iv_atm(ch.calls, ch.puts, spot, dte_iv)
        r["dte_iv"] = dte_iv

    inusuales, cadenas = [], []
    medio_plazo = [x for x in vencs if cfg["dte_flujo_min"] <= x[1] <= cfg["dte_flujo_max"]]
    for v, dte in medio_plazo[: cfg["max_vencimientos_flujo"]]:
        ch = t.option_chain(v)
        cadenas.append((v, ch))
        inusuales += flujo_inusual(ch.calls, "call", spot, dte, v, cfg)
        inusuales += flujo_inusual(ch.puts, "put", spot, dte, v, cfg)
    r.update(niveles_opciones(inusuales, cadenas, spot))

    r["n_contratos_inusuales"] = len(inusuales)
    r["prima_calls"] = sum(x["prima_usd"] for x in inusuales if x["tipo"] == "call")
    r["prima_puts"] = sum(x["prima_usd"] for x in inusuales if x["tipo"] == "put")
    top = sorted(inusuales, key=lambda x: x["prima_usd"], reverse=True)[:3]
    r["contratos_destacados"] = "; ".join(
        f"{x['tipo'].upper()} {x['strike']:g} {x['vencimiento']} vol {x['volumen']} / OI {x['oi']}" for x in top
    )

    r["iv_rank"], r["dias_historial_iv"] = iv_rank_propio(historial, ticker, r["iv30"], cfg["dias_min_iv_rank"])
    r["iv_vs_rv"] = round(r["iv30"] / r["rv20"], 2) if r["iv30"] and r["rv20"] else None
    r["dias_resultados"] = dias_hasta_resultados(t) if r["tipo_activo"] != "ETF" else None
    return puntuar(r, cfg)


# ----------------------------------------------------------------------------
# Módulo de divisas: compresión + COT + carry + bancos centrales
# ----------------------------------------------------------------------------

# (ticker Yahoo, moneda base, moneda cotizada, ETF de la moneda no-USD para medir IV)
PARES_DIVISAS = [
    ("EURUSD=X", "EUR", "USD", "FXE"),
    ("USDJPY=X", "USD", "JPY", "FXY"),
    ("GBPUSD=X", "GBP", "USD", "FXB"),
    ("AUDUSD=X", "AUD", "USD", "FXA"),
    ("NZDUSD=X", "NZD", "USD", None),
    ("USDCAD=X", "USD", "CAD", "FXC"),
    ("USDCHF=X", "USD", "CHF", "FXF"),
    ("USDMXN=X", "USD", "MXN", None),
    ("EURJPY=X", "EUR", "JPY", None),
    ("AUDJPY=X", "AUD", "JPY", None),
    ("GBPJPY=X", "GBP", "JPY", None),
    ("EURGBP=X", "EUR", "GBP", None),
    ("EURCHF=X", "EUR", "CHF", None),
    ("NZDJPY=X", "NZD", "JPY", None),
]

# Códigos CFTC de los futuros de divisas en CME (posición frente al USD)
COT_CODIGOS = {
    "EUR": "099741", "JPY": "097741", "GBP": "096742", "CHF": "092741",
    "CAD": "090741", "AUD": "232741", "NZD": "112741", "MXN": "095741",
}
COT_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"  # Legacy, solo futuros
COT_CACHE = "cot_divisas.csv"
BANCOS_CSV = "bancos_centrales.csv"


def descargar_cot(semanas: int = 160) -> pd.DataFrame:
    """Posición neta de los especuladores (no comerciales) por divisa. Usa caché si falla."""
    import requests
    desde = (pd.Timestamp.today() - pd.Timedelta(weeks=semanas)).strftime("%Y-%m-%d")
    codigos = ",".join(f"'{c}'" for c in COT_CODIGOS.values())
    params = {
        "$select": "report_date_as_yyyy_mm_dd,cftc_contract_market_code,"
                   "noncomm_positions_long_all,noncomm_positions_short_all,open_interest_all",
        "$where": f"cftc_contract_market_code in({codigos}) AND report_date_as_yyyy_mm_dd > '{desde}'",
        "$limit": 50000,
    }
    try:
        r = requests.get(COT_URL, params=params, timeout=60)
        r.raise_for_status()
        df = pd.DataFrame(r.json())
        if df.empty:
            raise ValueError("la CFTC no devolvió filas")
        df.to_csv(COT_CACHE, index=False)
    except Exception as e:
        if not os.path.exists(COT_CACHE):
            print(f"COT no disponible: {e}", file=sys.stderr)
            return pd.DataFrame()
        print(f"COT: uso la copia local ({e})", file=sys.stderr)
        df = pd.read_csv(COT_CACHE, dtype={"cftc_contract_market_code": str})
    return df


def percentiles_cot(cot: pd.DataFrame) -> dict:
    """{moneda: (percentil de la posición neta en ~3 años, fecha del informe)}"""
    if cot.empty:
        return {}
    d = cot.copy()
    d["fecha"] = pd.to_datetime(d["report_date_as_yyyy_mm_dd"]).dt.date
    for c in ("noncomm_positions_long_all", "noncomm_positions_short_all"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["neta"] = d["noncomm_positions_long_all"] - d["noncomm_positions_short_all"]
    codigo_a_moneda = {v: k for k, v in COT_CODIGOS.items()}
    salida = {}
    for codigo, g in d.groupby(d["cftc_contract_market_code"].astype(str).str.zfill(6)):
        moneda = codigo_a_moneda.get(codigo)
        s = g.sort_values("fecha")["neta"].dropna()
        if moneda and len(s) >= 52:
            salida[moneda] = (round(float((s < s.iloc[-1]).mean() * 100), 0), str(g["fecha"].max()))
    return salida


def cargar_bancos(ruta=BANCOS_CSV) -> tuple[dict, list]:
    avisos = []
    if not os.path.exists(ruta):
        return {}, [f"No encuentro {ruta}: sin carry ni reuniones"]
    b = pd.read_csv(ruta, dtype=str).fillna("")
    hoy = date.today()
    bancos = {}
    for _, f in b.iterrows():
        prox = None
        if f["proxima_reunion"]:
            prox = pd.Timestamp(f["proxima_reunion"]).date()
            if prox < hoy:
                avisos.append(f"{f['moneda']}: la reunión del {prox} ya pasó, actualiza tipo y fecha")
                prox = None
        bancos[f["moneda"]] = {"tipo": float(f["tipo_oficial"]), "proxima": prox, "banco": f["banco"]}
        if f["actualizado"] and (hoy - pd.Timestamp(f["actualizado"]).date()).days > 45:
            avisos.append(f"{f['moneda']}: tipos sin revisar desde {f['actualizado']}")
    return bancos, avisos


def puntuar_divisa(r: dict, cfg=CONFIG) -> dict:
    pts, motivos = 0.0, []
    base, cot = r["base"], r["cotizada"]

    # 1. Compresión (máx. 35)
    comp = [x for x in (r.get("atr_pctl"), r.get("bb_pctl")) if x is not None]
    if comp:
        c = float(np.mean(comp))
        pts += 35 * max(0.0, (50 - c) / 50)
        if c <= 20:
            motivos.append(f"Volatilidad comprimida (percentil {c:.0f} del año)")

    # 2. Posicionamiento extremo en el COT (máx. 25)
    pb, pq = r.get("cot_pctl_base"), r.get("cot_pctl_cotizada")
    extremos = [(m, p) for m, p in ((base, pb), (cot, pq)) if p is not None]
    if extremos:
        m, p = max(extremos, key=lambda x: abs(x[1] - 50))
        ext = abs(p - 50)
        pts += 25 * max(0.0, (ext - 30) / 20)
        if ext >= 40:
            lado = "largos" if p >= 50 else "cortos"
            motivos.append(f"Especuladores muy {lado} en {m} (percentil {p:.0f} en 3 años)")

    # 3. Carry (máx. 25): diferencial + posicionamiento cargado a favor del carry
    carry = r.get("carry_pp")
    cargado = False
    if carry is not None:
        pts += 10 * min(1.0, abs(carry) / 4)
        favorece = f"largo {base}/{cot}" if carry > 0 else f"corto {base}/{cot}"
        if abs(carry) >= 2:
            motivos.append(f"Carry {carry:+.2f} pp a favor de {favorece}")
        # ¿Está todo el mundo metido en el carry? (la divisa de alto tipo muy comprada o la de bajo tipo muy vendida)
        alta, baja = (base, cot) if carry > 0 else (cot, base)
        p_alta = pb if alta == base else pq
        p_baja = pq if baja == cot else pb
        if abs(carry) >= 1.5 and ((p_alta is not None and p_alta >= 85) or (p_baja is not None and p_baja <= 15)):
            cargado = True
            pts += 15
            motivos.append("Carry muy concurrido: riesgo de que se deshaga de golpe")

    # 4. Catalizador: reunión de alguno de los dos bancos centrales (máx. 15)
    dias = r.get("dias_reunion")
    if dias is not None and 2 <= dias <= 45:
        pts += 15
        motivos.append(f"Reunión de {r.get('banco_reunion')} en {dias} días")

    # 5. IV barata en el ETF de la divisa (máx. 5)
    if r.get("iv_vs_rv") is not None and r["iv_vs_rv"] <= 1.0:
        pts += 5
        motivos.append(f"IV del ETF por debajo de la volatilidad realizada ({r['iv_vs_rv']:.2f})")

    # Sesgo: lo que dicen carry y posicionamiento (no es predicción)
    partes = []
    if carry is not None and abs(carry) >= 1:
        partes.append(f"carry favorece {'largo' if carry > 0 else 'corto'}")
    if cargado:
        partes.append(f"riesgo de giro {'bajista' if carry > 0 else 'alcista'} si se deshace")
    elif extremos:
        m, p = max(extremos, key=lambda x: abs(x[1] - 50))
        if abs(p - 50) >= 40:
            # Extremo de largos en la divisa -> riesgo de caída de esa divisa
            cae_base = (m == base and p >= 50) or (m == cot and p < 50)
            partes.append(f"posible giro {'bajista' if cae_base else 'alcista'} del par por posicionamiento")
    r["puntuacion"] = round(pts, 1)
    r["motivos"] = " | ".join(motivos) if motivos else "-"
    r["sesgo_flujo"] = "; ".join(partes) if partes else "sin sesgo claro"
    return r


def analizar_divisa(yf, par, bancos: dict, cot_pct: dict, cfg=CONFIG) -> dict:
    ticker, base, cot, etf = par
    hist = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=False)
    if hist is None or len(hist) < 80:
        raise ValueError("histórico insuficiente")
    r = {"ticker": f"{base}/{cot}", "mercado": "divisas", "base": base, "cotizada": cot,
         **indicadores_precio(hist)}
    r["precio"] = round(float(hist["Close"].dropna().iloc[-1]), 5)

    # Carry: tipo oficial base - tipo oficial cotizada (anual, en puntos porcentuales)
    if base in bancos and cot in bancos:
        r["carry_pp"] = round(bancos[base]["tipo"] - bancos[cot]["tipo"], 3)
    else:
        r["carry_pp"] = None

    # Próxima reunión de cualquiera de los dos bancos
    hoy = date.today()
    proximas = [((bancos[m]["proxima"] - hoy).days, bancos[m]["banco"])
                for m in (base, cot) if m in bancos and bancos[m]["proxima"]]
    if proximas:
        r["dias_reunion"], r["banco_reunion"] = min(proximas)
    else:
        r["dias_reunion"], r["banco_reunion"] = None, None
    r["dias_resultados"] = r["dias_reunion"]  # mismo campo que usa n8n

    # COT (USD no tiene informe propio en esta lista: se deja en blanco)
    r["cot_pctl_base"] = cot_pct.get(base, (None, None))[0]
    r["cot_pctl_cotizada"] = cot_pct.get(cot, (None, None))[0]
    fechas = [cot_pct[m][1] for m in (base, cot) if m in cot_pct]
    r["cot_fecha"] = max(fechas) if fechas else None

    # IV del ETF de la divisa (aprox. 30 días) frente a la RV del par
    r["iv30"], r["iv_vs_rv"] = None, None
    if etf:
        try:
            t = yf.Ticker(etf)
            vencs = [(v, (datetime.strptime(v, "%Y-%m-%d").date() - hoy).days) for v in (t.options or [])]
            if vencs:
                v_iv, dte_iv = min(vencs, key=lambda x: abs(x[1] - cfg["dte_iv_objetivo"]))
                spot_etf = float(t.history(period="5d")["Close"].dropna().iloc[-1])
                ch = t.option_chain(v_iv)
                r["iv30"] = iv_atm(ch.calls, ch.puts, spot_etf, dte_iv)
                if r["iv30"] and r["rv20"]:
                    r["iv_vs_rv"] = round(r["iv30"] / r["rv20"], 2)
        except Exception:
            pass

    r.update({"iv_rank": None, "n_contratos_inusuales": 0, "prima_calls": 0, "prima_puts": 0,
              "contratos_destacados": ""})
    return puntuar_divisa(r, cfg)


def escanear_divisas(yf) -> tuple[list, list]:
    bancos, avisos = cargar_bancos()
    cot_pct = percentiles_cot(descargar_cot())
    if not cot_pct:
        avisos.append("Sin datos COT esta vez")
    resultados, errores = [], list(avisos)
    for i, par in enumerate(PARES_DIVISAS, 1):
        try:
            r = analizar_divisa(yf, par, bancos, cot_pct)
            resultados.append(r)
            print(f"[{i}/{len(PARES_DIVISAS)}] {r['ticker']}: {r['puntuacion']} pts")
        except Exception as e:
            errores.append(f"{par[0]}: {e}")
            print(f"[{i}/{len(PARES_DIVISAS)}] {par[0]}: ERROR {e}")
        time.sleep(CONFIG["pausa_seg"])
    return resultados, errores


# ----------------------------------------------------------------------------
# Historial de IV, salida y envío
# ----------------------------------------------------------------------------

def cargar_historial(ruta=HISTORIAL_IV) -> pd.DataFrame:
    if os.path.exists(ruta):
        return pd.read_csv(ruta)
    return pd.DataFrame(columns=["fecha", "ticker", "iv30"])


def guardar_historial(historial: pd.DataFrame, resultados: list, ruta=HISTORIAL_IV):
    hoy = date.today().isoformat()
    nuevos = pd.DataFrame([{"fecha": hoy, "ticker": r["ticker"], "iv30": r["iv30"]}
                           for r in resultados if r.get("iv30")])
    if nuevos.empty:
        return
    base = historial[historial["fecha"] != hoy] if not historial.empty else historial
    pd.concat([base, nuevos], ignore_index=True).to_csv(ruta, index=False)


def enviar_n8n(url: str, token: str, resultados: list, errores: list, analizados: int, mercado: str = "acciones"):
    import requests

    def limpio(v):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v

    payload = {
        "fecha": date.today().isoformat(),
        "mercado": mercado,
        "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "analizados": analizados,
        "errores": errores[:20],
        "resultados": [{k: limpio(v) for k, v in r.items()} for r in resultados[:25]],
    }
    resp = requests.post(url, json=payload, headers={"x-escaner-token": token}, timeout=60)
    resp.raise_for_status()
    print(f"Enviado a n8n: HTTP {resp.status_code}")


REGISTRO = "registro_senales.csv"


def registrar_senales(resultados: list, mercado: str, ruta=REGISTRO):
    """Guarda todas las puntuaciones del día (sustituye a la tabla de n8n)."""
    hoy = date.today().isoformat()
    filas = pd.DataFrame([{
        "fecha": hoy, "mercado": mercado, "ticker": r.get("ticker"),
        "puntuacion": r.get("puntuacion"), "precio": r.get("precio"),
        "sesgo_flujo": r.get("sesgo_flujo"), "motivos": r.get("motivos"),
        "zona_flujo": r.get("zona_flujo"), "muro_calls": r.get("muro_calls"), "muro_puts": r.get("muro_puts"),
    } for r in resultados])
    if filas.empty:
        return
    if os.path.exists(ruta):
        base = pd.read_csv(ruta)
        base = base[~((base["fecha"] == hoy) & (base["mercado"] == mercado))]
        filas = pd.concat([base, filas], ignore_index=True)
    filas.to_csv(ruta, index=False)


def _html(t) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def enviar_telegram(resultados: list, errores: list, analizados: int, mercado: str = "acciones"):
    """Manda el top 10 directamente a Telegram (antes lo hacía n8n)."""
    import requests
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[sin Telegram configurado]")
        return
    icono = "💱" if mercado == "divisas" else "📊"
    lineas = [f"{icono} <b>Escáner de opciones · {mercado}</b> ({date.today().strftime('%d/%m/%Y')})",
              f"Top 10 de {analizados} analizados, por probabilidad de movimiento fuerte a 1-3 meses:", ""]
    for i, r in enumerate(resultados[:10], 1):
        motivos = str(r.get("motivos", "-"))
        if len(motivos) > 220:
            motivos = motivos[:217] + "..."
        lineas.append(f"<b>{i}. {_html(r.get('ticker'))}</b> · {r.get('puntuacion')} pts")
        if r.get("sesgo_flujo") and r.get("sesgo_flujo") != "sin sesgo claro":
            lineas.append(f"   ↳ {_html(r.get('sesgo_flujo'))}")
        lineas.append(f"   {_html(motivos)}")
        if r.get("zona_flujo_txt"):
            lineas.append(f"   🎯 Dinero nuevo en: {_html(r['zona_flujo_txt'])}")
        if r.get("muro_calls") or r.get("muro_puts"):
            f = lambda x: f"{x:g}" if isinstance(x, (int, float)) and x == x else "—"
            lineas.append(f"   🧱 Más contratos abiertos: calls en {f(r.get('muro_calls'))} · puts en {f(r.get('muro_puts'))}")
    if errores:
        lineas += ["", f"⚠️ Avisos ({len(errores)}): " + _html("; ".join(errores[:5]))]
    lineas += ["", "Candidatos para investigar, no señales de compra."]
    texto = "\n".join(lineas)
    while texto:                              # Telegram admite 4096 caracteres por mensaje
        trozo, texto = texto[:4000], texto[4000:]
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": trozo, "parse_mode": "HTML"}, timeout=30)
        if not r.ok:
            print("Error Telegram:", r.text, file=sys.stderr)


def cargar_universo(ruta: str | None) -> list:
    if not ruta:
        return UNIVERSO_DEFECTO
    with open(ruta, encoding="utf-8") as f:
        return [l.strip().upper() for l in f if l.strip() and not l.startswith("#")]


def main():
    ap = argparse.ArgumentParser(description="Escáner de movimiento fuerte a medio plazo")
    ap.add_argument("--universo", help="archivo .txt con un ticker por línea")
    ap.add_argument("--excel", action="store_true", help="exportar también a Excel")
    ap.add_argument("--sin-envio", action="store_true", help="no enviar a Telegram")
    ap.add_argument("--divisas", action="store_true", help="escanear pares de divisas (carry, COT, bancos centrales)")
    args = ap.parse_args()

    import yfinance as yf

    if args.divisas:
        resultados, errores = escanear_divisas(yf)
        resultados.sort(key=lambda r: r["puntuacion"], reverse=True)
        columnas = ["ticker", "puntuacion", "sesgo_flujo", "motivos", "precio", "carry_pp",
                    "cot_pctl_base", "cot_pctl_cotizada", "cot_fecha", "dias_reunion", "banco_reunion",
                    "atr_pctl", "bb_pctl", "rango20_pct", "rv20", "iv30", "iv_vs_rv"]
        df = pd.DataFrame(resultados).reindex(columns=columnas)
        nombre = f"escaner_divisas_{date.today().isoformat()}"
        df.to_csv(f"{nombre}.csv", index=False)
        if args.excel:
            df.to_excel(f"{nombre}.xlsx", index=False)
        print(f"\nGuardado {nombre}.csv  ({len(resultados)} pares; avisos/errores: {len(errores)})")
        for e in errores:
            print(" -", e)
        print(df.head(10)[["ticker", "puntuacion", "sesgo_flujo", "motivos"]].to_string(index=False))
        registrar_senales(resultados, "divisas")
        if not args.sin_envio:
            enviar_telegram(resultados, errores, len(PARES_DIVISAS), mercado="divisas")
        return

    universo = cargar_universo(args.universo)
    historial = cargar_historial()
    resultados, errores = [], []

    for i, tk in enumerate(universo, 1):
        try:
            r = analizar_ticker(yf, tk, historial)
            resultados.append(r)
            print(f"[{i}/{len(universo)}] {tk}: {r['puntuacion']} pts")
        except Exception as e:
            errores.append(f"{tk}: {e}")
            print(f"[{i}/{len(universo)}] {tk}: ERROR {e}")
        time.sleep(CONFIG["pausa_seg"])

    resultados.sort(key=lambda r: r["puntuacion"], reverse=True)
    guardar_historial(historial, resultados)

    columnas = ["ticker", "puntuacion", "sesgo_flujo", "motivos", "precio", "iv30", "iv_rank",
                "dias_historial_iv", "rv20", "iv_vs_rv", "atr_pctl", "bb_pctl", "rango20_pct",
                "n_contratos_inusuales", "prima_calls", "prima_puts", "contratos_destacados",
                "dias_resultados", "short_float_pct", "tipo_activo",
                "zona_flujo", "zona_flujo_pct", "zona_flujo_txt", "muro_calls", "muro_puts"]
    df = pd.DataFrame(resultados).reindex(columns=columnas)
    nombre = f"escaner_{date.today().isoformat()}"
    df.to_csv(f"{nombre}.csv", index=False)
    if args.excel:
        df.to_excel(f"{nombre}.xlsx", index=False)
    print(f"\nGuardado {nombre}.csv  ({len(resultados)} activos, {len(errores)} errores)")
    print(df.head(10)[["ticker", "puntuacion", "sesgo_flujo", "motivos"]].to_string(index=False))

    registrar_senales(resultados, "acciones")
    if not args.sin_envio:
        enviar_telegram(resultados, errores, len(universo), mercado="acciones")


if __name__ == "__main__":
    main()
