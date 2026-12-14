# Bot de trading: ruptura de la apertura de Wall Street (BTC/EUR)

## Qué hace

Cada día laborable, a las 15:30 (hora de Madrid), abre la bolsa de Nueva York. El bot:

1. Marca el máximo y el mínimo de Bitcoin en los primeros 15 minutos (el "rango de apertura").
2. Compra si el precio rompe ese máximo, está por encima de la VWAP, el volumen sube y la subida no está ya muy estirada.
3. Analiza la calidad de la señal (volumen, fuerza, tendencia del día, cierre de la vela) y le pone una nota de 0 a 1.
4. Decide cuánto arriesgar según esa nota: entre un 2% y un 5% del saldo. Si lleva varias pérdidas seguidas, arriesga menos.
5. Pone el stop bajo el mínimo del rango y el objetivo a 2 veces el riesgo.
6. Vende al tocar el stop o el objetivo, si pasan 90 minutos o como muy tarde a las 17:30 (hora de Madrid).

Hace como mucho 2 operaciones al día y no compra después de las 16:30. Deja de operar ese día si pierde un 10%, y se para del todo si el saldo baja de 500€. Los beneficios se reinvierten solos, porque todo se calcula sobre el saldo del momento.

Arranca en **modo simulación**: usa precios reales de Bitvavo, pero dinero ficticio (1.000€). No necesita cuenta en Bitvavo.

## Ponerlo en marcha (gratis, en GitHub)

Mejor desde un ordenador, porque desde el móvil subir archivos a GitHub es incómodo.

1. Crea una cuenta en **github.com**.
2. Pulsa **New repository**. Nombre: `bot-trading`. Márcalo como **Public**, porque así los minutos de ejecución son gratis e ilimitados. Tus claves no se verán, ya que van guardadas aparte y cifradas.
3. Dentro del repositorio, pulsa **Add file → Upload files** y sube estos archivos: `bot.py`, `strategy.py`, `backtest.py`, `config.json` y `requirements.txt`.
4. Pulsa **Add file → Create new file**. Como nombre escribe exactamente `.github/workflows/bot.yml` y pega dentro el contenido de ese mismo archivo del zip. Repite el paso con `.github/workflows/backtest.yml`.
5. Ve a **Settings → Actions → General → Workflow permissions**, marca **Read and write permissions** y guarda. Así el bot puede guardar su saldo y sus operaciones.
6. En la pestaña **Actions**, activa los workflows si te lo pide.

Desde ese momento el bot se ejecuta solo de lunes a viernes. Cada día puedes mirar:

- `operaciones.csv`: cada compra y venta, con su resultado.
- `bot.log`: lo que ha ido pensando el bot vela a vela.
- `estado.json`: el saldo de la simulación.

## Probar con datos históricos

Pestaña **Actions → Prueba con datos históricos → Run workflow**, y pones los días (por ejemplo 180). Cuando termine, el resumen aparece en la misma página:

- **rentabilidad_pct**: lo que habría ganado o perdido.
- **acierto_pct**: el porcentaje de operaciones ganadoras.
- **factor_beneficio**: si es mayor que 1, ganó más de lo que perdió.
- **caida_maxima_pct**: la peor caída desde un máximo.
- **comisiones_aprox_eur**: lo que se habría ido en comisiones.

## Pasar a dinero real (solo si la simulación va bien varias semanas)

1. Abre y verifica tu cuenta en **Bitvavo** e ingresa los 100€.
2. En Bitvavo, crea una **clave API** con permisos de **ver** y **operar**. **NUNCA de retirar.**
3. En GitHub: **Settings → Secrets and variables → Actions → New repository secret**. Crea `BITVAVO_API_KEY` y `BITVAVO_API_SECRET` con los valores de la clave.
4. En `config.json`, cambia `"modo": "simulacion"` por `"modo": "real"`.

## Ajustes (config.json)

- `riesgo_min_pct` / `riesgo_max_pct`: el rango de riesgo por operación.
- `max_operaciones_dia`, `perdida_max_dia_pct`, `saldo_minimo_para_parar`: los frenos de seguridad.
- `exchange`: `bitvavo` o `kraken` (en Kraken las claves se llamarían distinto; pídemelo y lo adapto).
- `dias_sin_operar`: festivos de la bolsa de EE. UU.

## Avisos

- Esto no es asesoramiento financiero. La estrategia no tiene rentabilidad demostrada y puedes perder el dinero que metas.
- Sin apalancamiento, el bot como mucho invierte todo el saldo en una operación. Con stops de alrededor de un 0,5-1%, cada operación suele ganar o perder entre 0,5€ y 2€ con 100€ de capital.
- Las comisiones (0,25% al entrar y 0,25% al salir) son el gran enemigo de esta estrategia. Mira siempre cuánto se lleva el apartado de comisiones en las pruebas.
- Hacienda: cada venta es una ganancia o pérdida patrimonial que tendrás que declarar.

## Versión actual: bolsa + cripto (desde el 14-12-2026)

El bot opera **acciones y cripto (Bitcoin y Ethereum, en todas las ventanas)**, en simulación (1.000 € ficticios), en cuatro ventanas de lunes a viernes (hora de Madrid):

| Ventana | Horario | Bolsas |
|---|---|---|
| Apertura Europa | 9:00–11:00 | España, Reino Unido, Alemania |
| Apertura EE. UU. | 15:30–17:30 | EE. UU. |
| Cierre Europa | 16:30–17:25 | España, Reino Unido, Alemania |
| Cierre EE. UU. | 21:00–21:55 | EE. UU. |

- Velas de 1 minuto. En cada ventana marca el rango de los primeros 15 minutos y entra en la acción con la mejor señal (una posición cada vez, máximo 2 por ventana).
- Precios de Yahoo Finance (las bolsas europeas pueden llegar con ~15 min de retraso; la simulación sigue siendo coherente porque compra y vende con los mismos datos).
- Comisiones aproximadas de Interactive Brokers; en Reino Unido se suma el impuesto de timbre del 0,5 % al comprar.
- GitHub lo lanza cada hora; cada ejecución se encarga de las ventanas que empiezan pronto.
- Cada compra y venta se publica en la issue **"Operaciones en directo"**.
- **Cripto 24/7:** además, Bitcoin y Ethereum se operan todos los días (también fines de semana) en sesiones de 4 horas (00, 04, 08, 12, 16 y 20 h UTC): rango de los primeros 15 min, entradas durante 2 h y cierre a las 3 h 50 min.
- `backtest.py` es de la versión anterior (Bitcoin) y no aplica a la versión de bolsa.
