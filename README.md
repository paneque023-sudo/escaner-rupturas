# Escáner de rupturas (Hugo)

Vigila unos 160 activos (índices, materias primas, Nasdaq 100, divisas y 20 criptos)
en dos marcos:

- **Diario:** cada mañana a las 8:00 (hora de España) llega un resumen con las señales del día anterior.
- **4 horas:** el aviso llega al momento, en cuanto cierra la vela (de 23:00 a 7:00 llega sin sonido).

La regla es la misma en los dos:

- **VENTA:** una vela diaria **cierra** por debajo de la directriz alcista **y** por debajo de un soporte.
- **COMPRA:** una vela diaria **cierra** por encima de la directriz bajista **y** por encima de una resistencia.

Cada aviso trae el cierre, el nivel roto, un stop orientativo (encima o debajo del último
retesteo), el parcial, el objetivo, el beneficio/riesgo y una captura con las líneas.
**Solo avisa: la entrada la decides y la pones tú.**

## Puesta en marcha (una sola vez)

1. **Bot de Telegram.** En Telegram abre @BotFather, escribe `/newbot`, ponle nombre
   y copia el *token* que te da. Escribe cualquier cosa a tu bot nuevo.
   Para saber tu *chat id*, abre @userinfobot y copia el número que te da.
2. **Repositorio en GitHub.** Crea una cuenta en github.com si no la tienes y un repositorio
   nuevo (por ejemplo `escaner-rupturas`). Sube estos archivos, incluida la carpeta `.github`.
3. **Secretos.** En el repositorio: Settings → Secrets and variables → Actions →
   New repository secret. Crea dos:
   - `TELEGRAM_TOKEN` = el token de BotFather
   - `TELEGRAM_CHAT_ID` = tu chat id
4. **Prueba.** Pestaña Actions → "Escaner de rupturas" → Run workflow. En el campo
   *historico* escribe `^GSPC` y te llegarán al Telegram las señales que habría dado
   el S&P 500 en los últimos meses, para compararlas con tus gráficos.
5. Desde ahí funciona solo: cada día hacia las 8:00 te llega el resumen (aunque no haya señales, para que sepas que ha funcionado).

## Ajustes (en `escaner.py`, arriba del todo)

| Ajuste | Qué hace |
|---|---|
| `K_PIVOTE` | Cuántas velas a cada lado confirman un mínimo o máximo |
| `TOQUES_MIN` | Toques mínimos para que un soporte/resistencia cuente |
| `TOL_NIVEL_ATR` | Cuánto pueden distar dos toques para ser el mismo nivel |
| `SEPARACION_MIN` | Velas mínimas entre los dos puntos de la directriz |
| `PENDIENTE_MIN_ATR` | Descarta directrices casi planas |
| `MAX_VELAS_DESDE_ROTURA` | Antigüedad máxima de la rotura de la directriz |

Para añadir o quitar activos, edita `activos.py`.

## Notas

- Los datos vienen de Yahoo Finance (gratis).
- Directriz válida: dos mínimos (o máximos) reales; cada uno cuenta solo si después el precio rompió el máximo (o mínimo) anterior.
- Las líneas las traza el programa: no siempre serán idénticas a las tuyas.
  Por eso cada aviso lleva la captura, para que des el visto bueno.
- `estado.json` guarda los avisos ya enviados para no repetirlos.

---

# Escáner de opciones (carpeta `opciones/`)

Antes funcionaba en el portátil con n8n Cloud; ahora va aquí, en GitHub, y manda directamente a Telegram.

- **Cuándo:** de lunes a viernes, una vez al día, en el primer hueco que dé GitHub a partir de las 8:00 (hora de España; GitHub retrasa los horarios, así que la hora varía). Llegan dos mensajes: acciones/ETF y divisas.
- **Qué hace:** puntúa de 0 a 100 la probabilidad de movimiento fuerte a 1-3 meses (volatilidad comprimida,
  IV barata, flujo inusual de opciones a 45-120 días, resultados próximos, short interest; en divisas, COT y carry).
- **Histórico:** `historial_iv.csv` (para el IV Rank propio), `cot_divisas.csv` (copia del informe COT) y
  `registro_senales.csv` (todas las puntuaciones de cada día, para comprobar más adelante si funcionan).
- **Mantenimiento:** después de cada reunión de un banco central, actualizar `opciones/bancos_centrales.csv`
  (tipo oficial y fecha de la próxima reunión). Si una fecha ya pasó, el mensaje de Telegram lo avisa.
- **Lanzarlo a mano:** pestaña Actions → "Escaner de opciones" → Run workflow.

## Cruce rupturas + opciones

Cada aviso de rupturas mira el último resultado del escáner de opciones para ese activo (o su ETF: S&P 500 → SPY,
Nasdaq → QQQ, oro → GLD…) y añade una línea 🔗: **A FAVOR** si el dinero de opciones apunta en la misma dirección,
**EN CONTRA** si apunta al revés, o neutral. En divisas solo da contexto (posicionamiento y carry).
El escáner de opciones incluye el Nasdaq 100 (`opciones/universo.txt`) para que coincidan más activos.
