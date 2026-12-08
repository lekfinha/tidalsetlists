#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "httpx",
#   "python-dotenv",
#   "tidalapi",
#   "rich",
# ]
# ///
"""Crea una playlist en Tidal a partir de una o más setlists de setlist.fm.

Uso:
    uv run tidalsetlists.py <url_o_id> [<url_o_id> ...] [--name NOMBRE] [--include-tape]
    uv run tidalsetlists.py            # modo interactivo, pide URLs por stdin

Requiere SETLISTFM_API_KEY en el entorno o en un archivo .env.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import httpx
import tidalapi
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

SETLISTFM_API = "https://api.setlist.fm/rest/1.0/setlist/{id}"
SESSION_FILE = Path(__file__).parent / "tidal_session.json"
BAD_KEYWORDS = ("karaoke", "tribute", "made famous by", "cover")
GOOD_MATCH_THRESHOLD = 0.5
BATCH_SIZE = 25

console = Console()


# --------------------------------------------------------------------------
# Texto / parsing
# --------------------------------------------------------------------------

def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def extract_setlist_id(value: str) -> str:
    """Extrae el setlistId de una URL de setlist.fm (sin query/fragment) o lo devuelve si ya es un id."""
    path = re.sub(r"[?#].*$", "", value.strip())
    match = re.search(r"-([0-9a-fA-F]{5,10})\.html$", path)
    if match:
        return match.group(1).lower()
    if re.fullmatch(r"[0-9a-fA-F]{5,10}", value.strip()):
        return value.strip().lower()
    raise ValueError(f"No se pudo extraer un setlistId de: {value!r}")


def split_medley(title: str) -> list[str]:
    parts = re.split(r" / | > ", title)
    return [p.strip() for p in parts if p.strip()]


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


# --------------------------------------------------------------------------
# setlist.fm
# --------------------------------------------------------------------------

def fetch_setlist(setlist_id: str, api_key: str) -> dict:
    resp = httpx.get(
        SETLISTFM_API.format(id=setlist_id),
        headers={"Accept": "application/json", "x-api-key": api_key},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def extract_songs(setlist: dict, include_tape: bool) -> list[dict]:
    """Devuelve, en orden, cada canción (medleys ya separados) con su artista/cover."""
    concert_artist = setlist.get("artist", {}).get("name", "")
    songs: list[dict] = []
    for set_block in _as_list(setlist.get("sets", {}).get("set")):
        for song in _as_list(set_block.get("song")):
            if song.get("tape") and not include_tape:
                continue
            name = song.get("name", "").strip()
            if not name:
                continue
            cover_artist = song.get("cover", {}).get("name") if song.get("cover") else None
            for part in split_medley(name):
                songs.append({
                    "title": part,
                    "concert_artist": concert_artist,
                    "cover_artist": cover_artist,
                })
    return songs


# --------------------------------------------------------------------------
# Tidal: sesión
# --------------------------------------------------------------------------

def load_tidal_session() -> tidalapi.Session:
    session = tidalapi.Session()
    if SESSION_FILE.exists():
        data = json.loads(SESSION_FILE.read_text())
        expiry = datetime.fromisoformat(data["expiry_time"]) if data.get("expiry_time") else None
        try:
            session.load_oauth_session(
                data["token_type"], data["access_token"], data.get("refresh_token"), expiry
            )
            if not session.check_login() and data.get("refresh_token"):
                # El access_token expiró: intenta refrescarlo antes de pedir login de nuevo.
                if session.token_refresh(data["refresh_token"]):
                    session.load_oauth_session(
                        session.token_type, session.access_token, data.get("refresh_token"), session.expiry_time
                    )
        except Exception:
            pass
        if session.check_login():
            save_tidal_session(session)
            return session
    console.print("[yellow]Necesitas iniciar sesión en Tidal (se abrirá un flujo OAuth)...[/yellow]")
    session.login_oauth_simple(fn_print=console.print)
    save_tidal_session(session)
    return session


def save_tidal_session(session: tidalapi.Session) -> None:
    expiry = session.expiry_time
    SESSION_FILE.write_text(json.dumps({
        "token_type": session.token_type,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expiry_time": expiry.isoformat() if expiry else None,
    }))


# --------------------------------------------------------------------------
# Tidal: búsqueda y matching
# --------------------------------------------------------------------------

def score_track(track, title: str, artist: str) -> float:
    track_artists = ", ".join(a.name for a in getattr(track, "artists", []) or [])
    if not track_artists:
        track_artists = getattr(getattr(track, "artist", None), "name", "") or ""
    title_sim = similarity(title, track.name)
    artist_sim = similarity(artist, track_artists)
    score = title_sim * 0.6 + artist_sim * 0.4
    haystack = normalize(f"{track.name} {track_artists}")
    if any(kw in haystack for kw in BAD_KEYWORDS):
        score -= 0.4
    return max(score, 0.0)


def search_track(session: tidalapi.Session, title: str, artist: str) -> tuple[object | None, float]:
    query = f"{artist} {title}".strip()
    results = session.search(query).get("tracks", [])
    if not results:
        results = session.search(title).get("tracks", [])
    candidates = [t for t in results if getattr(t, "available", True)]
    if not candidates:
        return None, 0.0
    best = max(candidates, key=lambda t: score_track(t, title, artist))
    return best, score_track(best, title, artist)


def resolve_track(session: tidalapi.Session, song: dict) -> tuple[object | None, bool]:
    """Devuelve (track, used_fallback). Busca primero por la banda del concierto,
    y si no hay buen match y la canción es cover, cae al artista original."""
    track, score = search_track(session, song["title"], song["concert_artist"])
    if score >= GOOD_MATCH_THRESHOLD:
        return track, False
    if song["cover_artist"]:
        fallback_track, fallback_score = search_track(session, song["title"], song["cover_artist"])
        if fallback_score > score:
            return (fallback_track if fallback_score >= GOOD_MATCH_THRESHOLD else None), True
    return (track if score >= GOOD_MATCH_THRESHOLD else None), False


# --------------------------------------------------------------------------
# Orquestación
# --------------------------------------------------------------------------

def build_playlist_name(artists: list[str]) -> str:
    seen = []
    for a in artists:
        if a not in seen:
            seen.append(a)
    return f"{' + '.join(seen)} ({datetime.now():%Y-%m-%d})"


def add_tracks_in_batches(playlist, track_ids: list[int]) -> None:
    for i in range(0, len(track_ids), BATCH_SIZE):
        playlist.add(track_ids[i:i + BATCH_SIZE])


def run(urls: list[str], name: str | None, include_tape: bool) -> int:
    load_dotenv()
    api_key = os.environ.get("SETLISTFM_API_KEY")
    if not api_key:
        console.print("[red]Falta SETLISTFM_API_KEY (variable de entorno o .env).[/red]")
        return 1

    all_songs: list[dict] = []
    for i, url in enumerate(urls):
        try:
            setlist_id = extract_setlist_id(url)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            continue
        console.print(f"[bold cyan]Procesando setlist {setlist_id}[/bold cyan] ({url})")
        try:
            setlist = fetch_setlist(setlist_id, api_key)
        except httpx.HTTPError as e:
            console.print(f"[red]Error consultando setlist.fm: {e}[/red]")
            continue
        songs = extract_songs(setlist, include_tape)
        console.print(f"  -> {len(songs)} canciones encontradas")
        all_songs.extend(songs)
        if i < len(urls) - 1:
            time.sleep(0.5)

    if not all_songs:
        console.print("[red]No se encontraron canciones en ninguna setlist.[/red]")
        return 1

    session = load_tidal_session()

    track_ids: list[int] = []
    missing: list[str] = []
    for song in all_songs:
        track, used_fallback = resolve_track(session, song)
        label = f"{song['title']} — {song['concert_artist']}"
        if track is None:
            console.print(f"  [red]✗ no encontrada:[/red] {label}")
            missing.append(label)
            continue
        track_ids.append(track.id)
        tag = " [yellow](fallback cover)[/yellow]" if used_fallback else ""
        console.print(f"  [green]✓[/green] {label} -> {track.name} — {', '.join(a.name for a in track.artists)}{tag}")

    if not track_ids:
        console.print("[red]Ninguna canción pudo ser emparejada en Tidal.[/red]")
        return 1

    playlist_name = name or build_playlist_name([s["concert_artist"] for s in all_songs])
    playlist = session.user.create_playlist(playlist_name, "Creada con tidalsetlists")
    add_tracks_in_batches(playlist, track_ids)

    console.print(f"\n[bold green]Playlist creada:[/bold green] {playlist_name}")
    console.print(f"[bold]https://tidal.com/browse/playlist/{playlist.id}[/bold]")

    table = Table(title="Resumen")
    table.add_column("Total canciones")
    table.add_column("Agregadas")
    table.add_column("Omitidas/no encontradas")
    table.add_row(str(len(all_songs)), str(len(track_ids)), str(len(missing)))
    console.print(table)
    if missing:
        console.print("[yellow]No encontradas:[/yellow] " + "; ".join(missing))

    return 0


def self_test() -> None:
    assert extract_setlist_id(
        "https://www.setlist.fm/setlist/metallica/2023/estadio-river-plate-buenos-aires-argentina-13d6a3c5.html?tour=x"
    ) == "13d6a3c5"
    assert extract_setlist_id("13D6A3C5") == "13d6a3c5"
    assert extract_setlist_id(
        "https://www.setlist.fm/setlist/arca/2026/maravilla-studios-mexico-city-mexico-37a35bf.html"
    ) == "37a35bf"
    assert normalize("Déjà Vu, Mañana!") == "deja vu manana"
    assert split_medley("Say It Ain't So / All Apologies") == ["Say It Ain't So", "All Apologies"]
    assert split_medley("One > Master of Puppets") == ["One", "Master of Puppets"]
    assert similarity("Enter Sandman", "enter sandman") == 1.0
    print("self-test OK")


def main() -> None:
    parser = argparse.ArgumentParser(description="Crea una playlist en Tidal desde setlists de setlist.fm")
    parser.add_argument("urls", nargs="*", help="URLs (o IDs) de setlist.fm, en el orden deseado")
    parser.add_argument("--name", help="Nombre de la playlist (por defecto: artistas + fecha)")
    parser.add_argument("--include-tape", action="store_true", help="Incluir pistas grabadas (tape)")
    parser.add_argument("--self-test", action="store_true", help="Ejecuta chequeos internos y sale")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return

    urls = args.urls
    if not urls:
        console.print("Introduce las URLs de setlist.fm (una por línea, línea vacía para terminar):")
        while True:
            line = input("> ").strip()
            if not line:
                break
            urls.append(line)

    if not urls:
        console.print("[red]No se proporcionaron URLs.[/red]")
        sys.exit(1)

    sys.exit(run(urls, args.name, args.include_tape))


if __name__ == "__main__":
    main()
