# Lista de activos que vigila el escáner (símbolos de Yahoo Finance).
# Para añadir o quitar uno, edita la lista correspondiente.
# Si un símbolo deja de existir, el escáner lo salta sin romperse.

INDICES = {
    "^GSPC": "S&P 500",
    "^NDX": "Nasdaq 100",
    "^DJI": "Dow Jones",
    "^RUT": "Russell 2000",
    "^GDAXI": "DAX",
    "^IBEX": "IBEX 35",
    "^STOXX50E": "Euro Stoxx 50",
    "^FTSE": "FTSE 100",
    "^FCHI": "CAC 40",
    "^N225": "Nikkei 225",
}

MATERIAS_PRIMAS = {
    "GC=F": "Oro",
    "SI=F": "Plata",
    "CL=F": "Petróleo WTI",
    "BZ=F": "Petróleo Brent",
    "NG=F": "Gas natural",
    "HG=F": "Cobre",
    "PL=F": "Platino",
}

NASDAQ_100 = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "AVGO", "TSLA", "COST",
    "NFLX", "AMD", "PEP", "ADBE", "CSCO", "TMUS", "LIN", "INTU", "QCOM", "TXN",
    "AMGN", "ISRG", "AMAT", "BKNG", "HON", "CMCSA", "VRTX", "PANW", "ADP", "GILD",
    "MU", "ADI", "SBUX", "LRCX", "MELI", "KLAC", "MDLZ", "INTC", "CTAS", "PYPL",
    "SNPS", "CDNS", "REGN", "CRWD", "MAR", "ORLY", "CEG", "ABNB", "MRVL", "FTNT",
    "CSX", "WDAY", "ADSK", "ROP", "DASH", "PCAR", "NXPI", "CHTR", "MNST", "AEP",
    "PAYX", "TTD", "CPRT", "FAST", "ROST", "KDP", "ODFL", "EA", "BKR", "VRSK",
    "CTSH", "FANG", "EXC", "GEHC", "XEL", "DDOG", "KHC", "LULU", "IDXX", "CCEP",
    "TEAM", "ZS", "CSGP", "ANSS", "TTWO", "ON", "DXCM", "CDW", "BIIB", "WBD",
    "GFS", "MDB", "ILMN", "ARM", "PLTR", "APP", "AXON", "MSTR", "SHOP", "AZN",
]

DIVISAS = {
    "EURUSD=X": "EUR/USD",
    "GBPUSD=X": "GBP/USD",
    "USDJPY=X": "USD/JPY",
    "USDCHF=X": "USD/CHF",
    "AUDUSD=X": "AUD/USD",
    "USDCAD=X": "USD/CAD",
    "NZDUSD=X": "NZD/USD",
    "EURGBP=X": "EUR/GBP",
    "EURJPY=X": "EUR/JPY",
    "GBPJPY=X": "GBP/JPY",
}

CRIPTOS = {
    "BTC-USD": "Bitcoin",
    "ETH-USD": "Ethereum",
    "BNB-USD": "BNB",
    "SOL-USD": "Solana",
    "XRP-USD": "XRP",
    "ADA-USD": "Cardano",
    "DOGE-USD": "Dogecoin",
    "TRX-USD": "Tron",
    "AVAX-USD": "Avalanche",
    "LINK-USD": "Chainlink",
    "DOT-USD": "Polkadot",
    "LTC-USD": "Litecoin",
    "BCH-USD": "Bitcoin Cash",
    "XLM-USD": "Stellar",
    "ATOM-USD": "Cosmos",
    "NEAR-USD": "Near",
    "UNI7083-USD": "Uniswap",
    "ETC-USD": "Ethereum Classic",
    "HBAR-USD": "Hedera",
    "SUI20947-USD": "Sui",
}


def todos():
    """Devuelve {símbolo: nombre bonito} con todos los activos."""
    activos = {}
    activos.update(INDICES)
    activos.update(MATERIAS_PRIMAS)
    activos.update({t: t for t in NASDAQ_100})
    activos.update(DIVISAS)
    activos.update(CRIPTOS)
    return activos


def mercado_24h(simbolo):
    """Criptos, divisas y futuros cotizan casi todo el día: velas de 4 h por reloj (UTC).
    El resto (acciones e índices) por sesión, como TradingView."""
    return simbolo.endswith("-USD") or simbolo.endswith("=X") or simbolo.endswith("=F")
