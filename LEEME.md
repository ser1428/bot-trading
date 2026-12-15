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

## Más autonomía (añadido el 14-12-2026, adaptado de day-trader-skill)

Se han incorporado al bot, como filtros automáticos, varias herramientas de
[day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) (Jake Schincariol, licencia MIT).
Todo está en `filtros.py`, y los ajustes en `config.json`, en el apartado `filtros`:

- **Opera toda la sesión, no solo en aperturas y cierres.** Hay dos ventanas nuevas de tipo `continua`:
  - **Sesión Europa**: de 9:00 a 17:25, hora de Madrid.
  - **Sesión EE. UU.**: de 15:30 a 21:55, hora de Madrid.

  En ellas el bot busca rupturas de consolidaciones, usando el rango de los últimos 30 minutos en lugar del rango de apertura. Siguen activas las cuatro ventanas de apertura y cierre con su técnica original.
- **Escáner de EE. UU.**: cada hora añade a la vigilancia hasta 8 acciones grandes y líquidas (más de 10 $ y más de 2.000 M$ de capitalización) que se mueven con volumen alto ese día. Suelen ser valores con noticias.
- **Noticias evaluadas, buenas o malas**: el bot no se limita a esquivarlas, sino que las valora con una nota de −1 (muy malas) a +1 (muy buenas). Para calcularla mira tres cosas:
  - El tono de los titulares de las últimas 36 h, en inglés y en español. Los más recientes pesan más.
  - La sorpresa de los resultados trimestrales frente a lo que esperaban los analistas.
  - Los hechos relevantes (8-K) publicados en la SEC, solo en EE. UU.

  Esa nota se suma a la nota de la señal (por 0,3). Las buenas noticias suben la nota, y con ella lo que se arriesga, y pueden hacer que compre con una señal técnica algo más floja. Las malas la bajan.

  No compra en tres casos:
  - Si la nota de las noticias es de −0,3 o menos.
  - Si la empresa presenta resultados hoy y todavía no se conocen.
  - Si hay un 8-K grave: quiebra, exclusión de cotización o cuentas no fiables.

  El escáner también ordena sus candidatos por noticias y descarta los que las tienen malas.
- **Time Machine**: antes de comprar, simula 5.000 veces el resto de la operación con 60 días de velas de 5 minutos a esa misma hora. Solo entra si el objetivo llega antes que el stop con la frecuencia necesaria para ganar dinero después de comisiones.
- **Gestor de riesgo**: aplica estas reglas antes de cada orden:
  - Beneficio/riesgo de al menos 1,0 después de comisiones.
  - Pérdida máxima del 3 % del saldo por operación (si se supera, recorta el importe).
  - Sin límite de operaciones: si ve una buena oportunidad, la ejecuta (de una en una).
  - Respeta el margen que queda hasta la pérdida máxima diaria.

Si una fuente de datos no responde, el filtro correspondiente se salta y lo anota en `bot.log`; el bot no se para.
Las pruebas sin conexión se lanzan con `python -m unittest discover -s tests -v`.

## En directo y sin huecos (15-12-2026)

- **Sin huecos entre ejecuciones:** cada ejecución pone en cola la siguiente al terminar, y GitHub la arranca en cuanto acaba la anterior (normalmente en 1–2 minutos). El horario de GitHub queda solo como red de seguridad.
- **Nunca se apaga por esperar:** pasa de una ventana a la siguiente, también de un día al siguiente. Si hay una posición abierta en el relevo, la retoma la siguiente ejecución.
- **Más rápido:**
  - Revisa el mercado cada 20 segundos y vigila la posición abierta cada 10.
  - Entra en cuanto el precio cruza el nivel, sin esperar a que cierre la vela de 1 minuto.
  - El rango de apertura y de cierre es ahora de 5 minutos.
  - Antes de abrir cada ventana deja precargados el Time Machine y las noticias, para decidir al instante.
- **Comisiones:** si el stop técnico queda muy pegado, lo aleja hasta un mínimo por mercado (EE. UU. 0,6 %, España y Alemania 1,2 %, Reino Unido 2 %, cripto 1 %) y reduce el tamaño de la posición. Así la comisión pesa menos frente al beneficio esperado. Exige un beneficio/riesgo neto de al menos 0,8; el Time Machine ya comprueba con las comisiones si las probabilidades compensan.
- **Estado en directo:** sube estado.json, operaciones.csv y bot.log al repositorio cada 30 minutos y después de cada venta.
- **Aviso de datos retrasados:** si un valor llega con más de 4 minutos de retraso (Yahoo Finance retrasa unos 15 minutos las bolsas europeas), lo anota en bot.log.

## Evaluación nueva y varias operaciones al día (16-12-2026)

Lo de este apartado sustituye a lo anterior cuando no coincida.

- **Time Machine corregido.** Antes exigía una cuota de aciertos que casi ningún precio podía alcanzar en unas horas. Ahora calcula el resultado medio esperado, incluidas las salidas por tiempo, y solo bloquea si es claramente negativo (−0,25 % o peor).
- **Tres tipos de entrada en velas de 5 minutos** (sesiones continuas y cripto): rebote en la VWAP, máximo del día y ruptura de 30 minutos.
- **Nota de la señal**: 35 % técnica, 30 % peso de los costes, 20 % estado del mercado (SPY o Bitcoin) y 15 % historial del tipo de entrada. Las noticias se suman después.
- **Ritmo diario**: si el bot va retrasado, baja la nota exigida; si ya ha operado, la sube. No es un tope ni una garantía.
- **Freno de mercado**: no compra si SPY o Bitcoin caen un 1,5 % o más en el día y están bajo su VWAP.
- **Posiciones más pequeñas**: hasta el 50 % del saldo en EE. UU. y el 15 % en cripto.
- **Más valores**: 14 de EE. UU., Solana y XRP.

`backtest.py` repite 60 días con estas reglas (sin noticias, escáner ni ruptura de apertura). Resultado del 17-10 al 15-12-2026: 158 operaciones, +42 € antes de costes y **−179 € netos** (−18 %). La estrategia no tiene ventaja demostrada: no usar con dinero real.
