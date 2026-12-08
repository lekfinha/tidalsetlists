# tidalsetlists

CLI que toma una o más URLs de [setlist.fm](https://www.setlist.fm) y crea una única playlist en Tidal, respetando el orden exacto de cada setlist (incluyendo encores) y de sus canciones.

## Requisitos

- Python 3.11+
- Cuenta de Tidal
- API key de [setlist.fm](https://api.setlist.fm/docs/1.0/index.html) (gratuita, se pide en su web)

## Instalación

### Opción A: con `uv` (sin instalar nada permanente)

```bash
uv run tidalsetlists.py --help
```

`uv` resuelve las dependencias (`httpx`, `python-dotenv`, `tidalapi`, `rich`) automáticamente a partir de la metadata incluida en el propio script.

### Opción B: instalar el comando `tidalsetlists` en un venv

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Esto deja el comando `tidalsetlists` disponible mientras el venv esté activo.

## Configuración

Copiá `.env.example` a `.env` y poné tu API key de setlist.fm:

```bash
cp .env.example .env
```

```
SETLISTFM_API_KEY=tu_api_key_aqui
```

## Uso

```bash
tidalsetlists <url1> [<url2> ...] [--name "Nombre de la playlist"] [--include-tape]
```

Si no pasás URLs, el script las pide por stdin (una por línea, línea vacía para terminar).

Ejemplo con varios setlists (se agregan en el orden dado):

```bash
tidalsetlists \
  https://www.setlist.fm/setlist/artista/2026/venue-abc12345.html \
  https://www.setlist.fm/setlist/otro-artista/2026/venue-37a35bf.html \
  --name "Festival 2026"
```

### Flags

- `--name` — nombre de la playlist (por defecto: artistas + fecha actual).
- `--include-tape` — incluye pistas marcadas como grabadas (`tape`) en el setlist, que por defecto se omiten.
- `--self-test` — corre chequeos internos (parsing de URLs, normalización, medleys) y sale, sin tocar red.

## Qué hace

- Extrae el `setlistId` de cada URL por regex (ignora query params/fragmentos) o acepta el ID directo.
- Recorre en orden todos los bloques de `sets.set`, incluyendo encores.
- Separa medleys (`Canción A / Canción B` o `Canción A > Canción B`) en canciones individuales.
- Si una canción es un cover, busca primero con la banda que tocó en vivo; si no hay buen match, cae al artista original del cover.
- Penaliza resultados de Tidal tipo karaoke/tribute/"made famous by"/cover al buscar el tema.
- Solo agrega tracks marcados como disponibles (`track.available`).
- Agrega los tracks a la playlist en lotes de 25.

## Sesión de Tidal

La primera vez pide loguearse vía OAuth (abre un link para autorizar desde el navegador). Las credenciales quedan guardadas en `tidal_session.json` (ignorado por git) para no tener que loguearse de nuevo en próximas corridas; si el access token expiró, se intenta refrescar automáticamente antes de pedir un login nuevo.

## Salida

Al terminar muestra el link directo a la playlist creada y un resumen de cuántas canciones se agregaron vs. cuántas no se encontraron en Tidal.
