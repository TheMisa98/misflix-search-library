# Arquitectura

Mapa de módulos, límites entre capas y el detalle de comportamiento real de cada
provider/flujo — incluyendo lo marcado como "verificado en vivo" (comportamiento
confirmado navegando/probando el sitio real, no asumido ni deducido del HTML). Si
cambia el contrato de un `Protocol` en `core/ports.py` o el límite entre capas,
este archivo se actualiza en el mismo cambio (ver regla en `CLAUDE.md`).

## Regla rápida de dependencias

- `misflix/core/` no importa clases concretas de `providers/`: solo define
  `Protocol`s (`ports.py`) y modelos puros (`models.py`). El dominio no sabe
  qué sitio se scrapea ni cómo.
- Con `infra/` la distinción es más fina, no un bloqueo total. Lo que tiene
  más de una implementación intercambiable en runtime va vía `Protocol`
  (`Downloader`, `HttpGetClient` — ver más abajo). Lo que es una utilidad
  técnica de una sola implementación (filesystem, extracción de `.rar`,
  IMDb, resolución de mediafire/antupload) no tiene nada que inyectar, así
  que `core/services/` la compone directo — eso no es una violación de DIP,
  es una capa de servicio haciendo lo que hace una capa de servicio.
  **Verificado en vivo (2026-08-12)**: la versión anterior de esta regla
  ("`core/` nunca importa `infra/`") describía una aspiración, no lo que el
  código realmente hacía — `download_service.py` ya importaba varias de esas
  utilidades directo, correctamente, desde el principio.
- `misflix/providers/` implementa los `Protocol`s de `core/ports.py`. Es la
  única capa que sabe qué HTML/API concreta corresponde a cada fuente.
- `misflix/cli/` no importa `infra/` en absoluto, ni siquiera esas
  utilidades de una sola implementación: todo lo que necesita de ahí (los
  cuatro tipos de excepción de un link caído incluidos, antes importados
  cada uno desde su propio módulo de `infra/`) se re-exporta desde
  `core/services/download_service.py` — el único punto de contacto entre la
  capa de comandos y los detalles técnicos (`LINK_ERRORS`, `ExtractionError`,
  `is_mediafire_url`, `is_zpaste_url`, `sanitize_filename`). Lo mismo para subtítulos:
  `cli/subs.py` toma todo (incluido `LibraryVideo`, `notify`, `open_store`) de
  `core/services/subtitle_service.py`.
- `misflix/cli/` y `misflix/ui/` son la única capa que puede importar
  Typer/Rich/`kitten` — el dominio no sabe que existe una terminal.

Lo que sí se sigue cumpliendo sin excepción: ninguna implementación
*intercambiable* de un detalle técnico se importa directo. Eso está reforzado
hoy por `core/ports.py`'s `Protocol`s (`SourceProvider`, `SeriesProvider`,
`AuthorProvider`, `SubtitleProvider`, `Downloader`) y por `base.HttpGetClient`, un `Protocol` estructural que deja a
`ZonaLerosProvider` inyectar `CloudflareHttpClient` donde un `StaticProvider`
común espera `HttpGetClient`, sin acoplarse a ninguna clase concreta.

## Capas

This is an interactive CLI (Typer) for searching and downloading movies/series/books
from scraped repos, rendering cover art in the terminal via Kitty's graphics protocol.
The codebase is layered so that adding a new scraping source never touches the CLI,
services, or UI:

- **`misflix/cli/`** — Typer commands only. `app.py` is the root: run with no
  subcommand, its callback opens `home.run()`, an interactive menu ("¿Qué quieres
  hacer?") whose entries call the same flows as the commands below, so nothing has to be
  remembered (Ctrl+C inside an entry goes back to the menu; at the menu, it exits). It
  also registers three Spanish shortcuts under a "Uso rápido" help panel — `buscar`
  (= `search movies`), `libro [--autor]` (= `search books`) and `pegar` (= `links`,
  asking first what's being pasted, via `links.paste`) — while the original English
  commands stay exactly as they were under "Más comandos", so nothing that already
  called them breaks (the systemd unit runs `misflix subs daemon`). Typer's fixed help
  strings (panel titles, `[required]`, `Aborted.`) are module constants in
  `typer.rich_utils`, overridden to Spanish at import; only the help option's own "Show
  this message and exit." is hard-coded inside Typer's vendored click, so it stays.
  Every command passes its help text explicitly (`help=`) instead of letting Typer use
  the docstring, which printed the Google-style `Args:` block on the help screen.
  `search.py` and `download.py` each expose two
  subcommands, `movies` and `books` (`search movies "query"` / `search books "query"`,
  `download movies <source> <id>` / `download books <source> <id>`), splitting by what
  the resolved `Media.kind` actually is rather than by which provider returned it — a
  provider can mix kinds (zona-leros resolves both MOVIE and SERIES, so `movies` covers
  both; `SearchService.search`'s `kinds` filter and `download.py`'s `_download` kind
  check are what enforce the split, see below). `search.py` and `download.py` share a
  single download flow (`download.run_download_flow`) so picking a result straight out
  of `search movies`/`search books` and running `download movies|books <source> <id>`
  behave the same way. After showing results, both search subcommands loop on
  `_prompt_pick_or_search_again`: a valid result number *within the currently drawn
  page* downloads it and asks again; anything else — plain text, or a number outside
  the visible page — is taken as a brand new query and fed straight back into another
  `service.search(...)`, so finding the right result doesn't require exiting and
  re-running the command with a different query. Only a blank answer ends the command.
  `search books --author/--autor/-a "query"` swaps that loop for `_author_loop`: the
  query is resolved to an author via `SearchService.search_authors` (only providers
  implementing `AuthorProvider`, see `core/` below), and only that author's own page
  is listed (`SearchService.get_author_books`) — no text matches, no matched series.
  When several authors match (lectulandia matches by substring: "king" yields 34),
  `_pick_author` auto-picks the one whose name equals the query ignoring
  case/accents/extra spaces (`search_service.exact_author_match`), and otherwise asks
  via `prompts.choose_author`. Both loops share `_browse_results` (paging + pick +
  download), so typing text in the author listing searches for another author.
  When a search returns more results than fit on screen, `views.show_results` (see
  below) truncates what it draws but not `results` itself; `_search_loop` keeps the
  full list and a `start` offset across prompts within the same query, and
  `_prompt_pick_or_search_again` — told `[start, end)`, the range actually drawn —
  returns the `_MORE` sentinel when the user types `m`/`mas`/`más` and there's more beyond
  `end`, which makes `_search_loop` redraw starting at `end` (same numbering carries
  over, since cards are labeled with their absolute position in `results`, not their
  position on the page) instead of treating "mas" as a new query; `mas` typed when
  there's nothing left to page just falls through as a literal new search, same as any
  other text. The prompt itself is a one-line hint ("Número → descargar · m → ver
  más · texto → buscar otra cosa · Enter → salir") instead of a sentence-long question.
  `browse_movies`/`browse_books` are the public entry points the shortcuts and the menu
  share with `search movies|books`. `config.py` shows the resolved settings as a table
  (each folder, the variable that sets it, and whether it exists — a missing library
  folder is the usual reason for "nothing found") plus which `.env` files were read;
  `misflix config` alone does the same as `config show`. No scraping or business logic
  lives here.
  - `links.py` covers the case where the user already has links resolved from before
    (ex. a Mediafire link for a whole series, gotten from a previous session) and wants
    to insert them directly, skipping `search`/a provider entirely — `links movies`
    (movie or series, same split as `search`/`download`) and `links books`, plus
    `paste()` (behind `misflix pegar` and the menu), which starts by asking what's being
    pasted — a movie, one episode, a whole season (one link per episode) or a book —
    instead of the old "¿Es una serie? [y/N]" followed by a second yes/no. It has no
    `query`/`source`/`media_id` arguments: everything is prompted interactively, since
    there's nothing to look up. It reuses `DownloadService.download_parts`/
    `extract_and_organize` and `prompts.collect_direct_links` (now parameterized with an
    `intro` override, since the default panel text assumes a browser step that doesn't
    happen here) — the same machinery `download.py` uses for a provider's
    `opens_externally` option, minus the "open the browser" step. It also imports
    `download.py`'s `run_with_retry`, `part_progress_factory`, `ExtractionError`, and
    the shared `download_and_extract_episode` (episode-style download+extract: own
    progress bar, flattened into the season folder instead of kept in its own
    subfolder — see the movie vs. episode distinction below) directly, since both stay
    inside `cli/`. A season inserted this way has no way to recover episode numbers
    from an arbitrary Mediafire link, so `links.py` numbers them sequentially from a
    user-given starting episode instead of parsing the URL (contrast with
    `_parse_code_from_url`, used only for zona-leros' own season-pack URLs, which do
    encode the episode). A manually-inserted book lands in its own subfolder
    (`books_dir/<Titulo>/<Titulo>.<ext>`, via `download_parts`) rather than flat in
    `books_dir` like the lectulandia/antupload path — an intentional, minor deviation:
    reusing `download_parts` (instead of a bespoke single-file path) is what gets
    Mediafire page resolution for free, at the cost of always creating a folder.
  - Dead links don't abort a download: `MediaFireResolveError` (page unreachable, or
    reachable but missing `#downloadButton` — Mediafire's "file no longer available"
    state), `DownloadError` (`infra/downloader.py`; any `httpx.HTTPError` while
    streaming, wrapped so the caller doesn't need to know about `httpx` — also deletes
    the partial file it was writing, so a cut-off download doesn't leave a corrupt `.rar`
    for `extract_rar`'s glob to trip over later), and `AntuploadResolveError` are caught
    together (`_LINK_ERRORS` in `download.py`) around every place a file actually gets
    downloaded — most commonly a network timeout partway through a multi-GB download,
    not necessarily a dead link. Every one of those points goes through `run_with_retry`
    (verified live: without it, a failed download just dropped the user back at the
    search prompt with no indication of what to do next — confusing enough that a
    number typed there, meant as "retry with option 4", got interpreted as a brand new
    search query instead), which asks to retry (reusing the same already-resolved
    option/urls, so no need to reopen the browser or re-paste links) before giving up;
    `None` from it means the user declined, at which point the caller shows a skip
    message and moves on (batch loops) or simply returns (a lone movie/book), so the
    flow only continues back to the search prompt once a download actually succeeded or
    the user explicitly gave up on retrying — not silently after any failure. When the
    retry loop sits inside a shared `progress_bar()` spanning multiple items (season
    pack episodes), `run_with_retry` is handed that `Progress` object to pause/resume
    around the confirm prompt, since rich's live refresh otherwise fights the prompt for
    the terminal; the other call sites build a fresh progress bar per attempt inside the
    retried callable itself, so it's simply gone (closed via its own `with`) by the time
    the except block runs. For a lone movie/book/episode/season pick, all this means a
    clean retry-or-bail prompt instead of a silent drop to the search prompt; inside
    `_download_episodes_batch` and `_download_season_packs_batch`, it means that one
    item is skipped (with a message, only after the user declines to retry it) and the
    loop moves on to the next one instead of losing the rest of the batch.
  - For a `MediaKind.SERIES` result, `get_download_options` on the series itself comes
    back empty (a series has no downloads of its own), so `run_download_flow` falls
    back to `_download_series`, which does all the rest of the work itself (it never
    hands options back for `run_download_flow` to keep processing — a series never has
    "one option" the way a movie does). It always asks `prompts.choose_series_mode`
    among up to five modes (built from `seasons_with_packs = get_seasons(series)`, a
    list of season numbers that have a full-season pack — empty for a provider without
    `get_seasons`, or for a series where no season got one):
    - `season_pack` (only offered if `seasons_with_packs` is non-empty) and
      `all_season_packs` (only offered if there's more than one season with a pack)
      both go through `_download_season_packs_batch`, given either a one-season list
      (`season_pack`) or the full `seasons_with_packs` list (`all_season_packs`) — a
      single season is just a batch of one, so both end up in the exact same place on
      disk.
    - `episode` and `season_batch`/`series_batch` all go through
      `_download_episodes_batch` the same way: `episode` calls the provider's
      `get_episodes`, lets the user pick one with `prompts.choose_episode`, and passes
      a one-item list; `season_batch`/`series_batch` pass a whole season's worth (via
      `download_service.group_episodes_by_season`) or every episode of the series.

    Both batch loops (`_download_season_packs_batch`, `_download_episodes_batch`) —
    always a "batch", even for the batch-of-one single-season/single-episode case —
    follow the same shape and cannot remove the one truly manual step: each
    season/episode paste needs its own fresh Turnstile solve (see the ad-locker note
    below), so the browser still opens once per item (`_collect_links_via_browser`).
    The links themselves no longer have to be copied, though: they're picked up from
    the browser's own HTTP cache as soon as the solve lands, with
    `collect_direct_links` only as the fallback. What they do remove is having to
    re-run the CLI and re-pick options for
    every item, and (when there's more than one) they ask to start just once
    (`prompts.confirm_batch_download`), reuse whichever host (MEGA/MEDIAFIRE) was
    picked for the first item on every later one where that host is available
    (`prompts.option_host`), and continue past errors/skips instead of aborting the
    whole batch. On disk, both organize a series identically to how the existing
    library under `/mnt/misflix/Misflix/Series` is laid out (Plex/Kodi convention):
    `<series_dir>/<Series>/Season NN/...` — `Season` in English, 2-digit zero-padded
    (`download_service.season_folder_name`), regardless of the series' own language.
    `_download_episodes_batch` names each file `<Series> - SxxEyy.ext` (season/episode
    parsed from the scraped title via `download_service.parse_episode_code`; falls back
    to season `00` and the raw title when a title has no `SxE`-shaped code) and, for a
    non-`opens_externally` episode option, downloads directly via
    `DownloadService.download`'s `filename_stem` override instead of going through the
    extract step.

    `_download_season_packs_batch` does **not** treat the season's urls the way a
    multi-part movie/episode download treats its urls (see below) — a "season pack" ad-
    locker page on zona-leros lists one independent, complete `.rar` per episode, not
    one archive split into `.partN.rar` volumes. Feeding those straight into
    `download_parts`/`extract_and_organize` as if they were volumes of one archive was
    an actual bug found live: `unrar` sees "Season 01.part1.rar" as a complete
    standalone archive (nothing in a genuinely single-volume `.rar`'s own header says
    "look for a continuation"), extracts only that first episode, reports success, and
    the code then deleted *all* the `.rar`s on the assumption extraction had used them
    — silently losing every other episode's still-unextracted archive. Instead, each url
    in the list is downloaded and extracted **individually** (`extract_and_flatten`,
    shared with `_download_episodes_batch`'s single-episode tail): season/episode number
    comes from `_parse_code_from_url` matching `S\d{1,2}E\d{1,2}` in the url itself (the
    real Mediafire filenames already contain it, e.g. `RCKYMRTS01E01_ZL.rar`), falling
    back to the url's position in the pasted list when a url has no such code.
- **`misflix/core/`** — framework-agnostic domain layer. `models.py` defines `MediaKind`
  (`MOVIE`/`SERIES`/`BOOK`), `Media`, `DownloadOption` (the latter has an
  `opens_externally` flag for sources whose download must be finished by hand in a
  browser), `Author` (`id`/`name`/`source`/`page_url`, what `AuthorProvider` returns), and `MOVIE_KINDS`/`BOOK_KINDS` (the `frozenset[MediaKind]` pairs that back
  the `movies`/`books` split in both `cli/search.py` and `cli/download.py` — kept in one
  place instead of redefined per CLI module). `ports.py` defines the `Protocol`s:
  `SourceProvider` (`search`/`get_media`/`get_download_options` — every provider),
  `SeriesProvider` (extends `SourceProvider` with `get_seasons`/`get_episodes`/
  `get_season_download_options`; `@runtime_checkable`, so `cli/download.py` narrows to
  it with `isinstance(provider, SeriesProvider)` instead of `getattr`-probing each
  method by name), `AuthorProvider` (extends `SourceProvider` with
  `search_authors(query) -> list[Author]`/`get_author_books(author) -> list[Media]`,
  also `@runtime_checkable`; only providers with a per-author page implement it —
  today lectulandia — and `SearchService.search_authors` skips the rest without
  calling them), and `Downloader` (the `download(url, dest_path, on_progress)`
  contract `DownloadService` is typed against, instead of the concrete
  `HttpxDownloader`, so the service layer depends on an abstraction rather than a
  specific implementation). `kinds` (a `set[MediaKind]`, e.g.
  `zona_leros.ZonaLerosProvider.kinds = {MOVIE, SERIES}`,
  `lectulandia.LectulandiaProvider.kinds = {BOOK}`) is a plain optional attribute, not
  part of any `Protocol` — still probed with `getattr` in `SearchService.search`, which
  uses it to skip querying a provider *before* calling it at all when none of its
  declared kinds match what's being searched for. This was a real bug, not just an
  optimization: without it, `search books "..."` (no explicit `source`) iterated every
  registered provider including zona-leros, so a books-only search still tripped
  zona-leros's Cloudflare Turnstile (opened the browser) even though its results
  would've been filtered out afterward anyway by `Media.kind`. A provider that doesn't
  declare `kinds` (or a test double) is still queried unconditionally, same as before
  this existed.
  `download_service.py` handles: a single streamed download (`DownloadService.download`,
  with an optional `filename_stem` override used by the batch flows below); movie-only
  `resolve_folder_name` (Plex-style `Titulo (anio)` via IMDb; falls back to the raw
  title/year on the `Media` when there's no IMDb match); `download_parts` (sequential
  multi-part downloads into a folder, resolving Mediafire pages to their direct link
  along the way, with a per-part progress callback; its optional `completed` dict, owned
  by the caller across `run_with_retry` attempts, records each part as it finishes and
  makes a retry skip those parts without touching the network — verified live: with
  Mediafire challenging every file page, a retry used to die again on part 1, which was
  already complete); `extract_and_organize` (unpack the
  downloaded `.rar` and flatten the video(s) out of it — see `infra/archives.py`; used
  for every single-item download: movies, single episodes, and now each individual
  episode inside a season pack too). It calls `extract_rar` without checking the
  result — verified live: Mediafire sometimes serves the video file itself, already
  uncompressed, no `.rar` involved at all, so `extract_rar` is a safe no-op in that case
  and `flatten_video` still finds the (already-there) video and organizes it the same
  way; only when *neither* an extracted nor an already-loose video turns up does it
  return `None`. Its sibling `extract_and_organize_season` (keeps *every* video found in
  one `.rar`, for a hypothetical provider whose season pack truly is one combined
  multi-episode archive) currently has no caller, since zona-leros's season packs turned
  out to be one independent `.rar` per episode instead (see above);
  `resolve_episode_stem` / `resolve_season_dir`
  (Plex-style `Serie - SxxEyy` file naming and `Serie/Season NN` folder for a single
  episode downloaded outside of a season pack); and `links_from_browser_cache` (the
  links of a zpaste paste the user unlocked in the browser, read from the browser's
  HTTP cache — see the ad-locker note under `providers/` below). The module-level
  functions
  `parse_episode_code` (extracts `(season, episode)` from a scraped episode title like
  `"Breaking Bad 5x1"`; `None` when a title has no `SxE`-shaped code),
  `group_episodes_by_season`, and `season_folder_name` (the shared `Season NN` format,
  in English and 2-digit zero-padded — matching the existing hand-organized library, not
  the site's own language) back the batch download flow in `cli/download.py`. See
  `tests/test_search_service.py`, `tests/test_download_service.py` for the fake-object
  pattern used to keep these testable without network access.
- **`misflix/providers/`** — one module per scraped repo, each implementing
  `SourceProvider` (`search`, `get_media`, `get_download_options`, plus `SeriesProvider`'s
  season/episode methods for series sources — see `core/ports.py`). `base.py`'s
  `StaticProvider` is the only base left (httpx + BeautifulSoup, for plain HTML sites;
  the old Playwright-based `DynamicProvider` was removed — see the Cloudflare note
  below); its `http` attribute is typed against `base.HttpGetClient`, a small structural
  `Protocol` (just `get(url) -> <something with .text>`) rather than the concrete
  `HttpClient`, so `ZonaLerosProvider` can hand it a `CloudflareHttpClient` instead
  (different class, same shape) without a type mismatch. New sources register
  themselves in `registry.py`.
  - **`zona_leros.py`** — the one real provider so far, covering both movies and
    series. The site sits behind a Cloudflare Managed Challenge (interactive Turnstile)
    that defeats Playwright even headed with a manual click, because Cloudflare
    fingerprints the CDP connection itself, not just `navigator.webdriver`. It uses
    `infra/cloudflare.py` instead of plain `httpx`. A series page has no downloads of
    its own: `get_media` disambiguates what kind of page an id refers to via prefixes
    (no prefix = movie at `/peliculas/<id>`, `series:` = series ficha at
    `/series/<id>`, `episode:` = a single episode at `/series/episode/<id>`, which does
    have downloads). `get_seasons`/`get_season_download_options` scrape season-pack
    buttons by walking the page in document order and pairing each `ul.ListEpisodios`
    with the `div#dw` download block(s) that follow it (there's no container element
    that groups them — see `_season_download_blocks`); not every series offers season
    packs. `get_download_options`/`get_season_download_options` only surface
    MEGA/MEDIAFIRE buttons (the other hosts are noise). Every button's `href` is a
    second-layer ad-locker link (`anomizador.zona-leros.com/l?hs=...`), never a direct
    host link — but the ad-locker doesn't actually hide anything: `hs` is just the
    destination URL, percent-encoded, base64'd and then ROT13'd. Verified live
    (2026-11-29): all 33 ad-locker links in the browser history decoded that way, 31 to
    a `zpaste.net` paste and 2 straight to `mediafire.com`. So the provider decodes it
    up front (`decode_adlocker_url`, applied by every option builder through
    `_download_url`) and `option.url` is the real destination; only an `hs` that
    doesn't decode keeps the raw ad-locker link. This also skips the ad-locker page
    itself, which is hosted on zona-leros and goes down along with the site. Options
    stay `opens_externally=True` either way. In `download.py`,
    `_try_resolve_without_browser` then uses a Mediafire destination directly (no
    browser, no request), sends a zpaste paste straight to the browser step, and only
    probes what's left (an ad-locker link that didn't decode) with
    `CloudflareHttpClient.try_get` — a single non-escalating request (see below, it
    never opens a browser on its own). That probe predates the decoding: verified live
    back then, some episode ad-locker links were a plain HTTP redirect chain straight
    to `mediafire.com`, so if the probe lands there, that link is used directly.

    A zpaste paste (`infra/zpaste.py`) is where the one manual step lives: its content
    only comes back as the response to a "Verify & Continue" form that needs a
    Turnstile token, which only a real browser produces. Verified live (2026-11-29):
    after the user solves it in Zen, a GET of the same URL with the browser's cookies
    (`cf_clearance` + `zpastenet_session`) still shows the form — zpaste doesn't keep
    the unlock in the session — so the site won't hand the links to anything but the
    browser that solved it. The browser does store that POST response in its HTTP disk
    cache, though (`infra/browser_cache.py`), so `download.py`'s
    `_collect_links_via_browser` opens the paste, notes when, and
    `prompts.wait_for_browser_links` polls `DownloadService.links_from_browser_cache`
    until a response for that URL written since then has the links
    (`div#zPaste-links`). The user only solves the Turnstile; nothing gets copied.
    Pressing Enter (or pasting the links anyway), a timeout, or any non-zpaste
    destination falls back to pasting them by hand (`prompts.collect_direct_links`).
  - **`lectulandia.py`** — book provider (epub/pdf) for lectulandia.com. Unlike
    zona-leros, a plain GET isn't challenged here (verified live), so this is a
    plain `StaticProvider`, no Cloudflare workaround needed. Each format button on
    a book page links to `/download.php?t=<1|2>&d=<code>&ti=<title>`, a page whose
    only job is to show a fake 11-second countdown before redirecting (via a
    `setTimeout` in `uCommon.js`) to `https://www.antupload.com/file/<linkCode>/` —
    verified live, nothing server-side actually depends on waiting out that
    countdown. Better still, `<linkCode>` doesn't need scraping off that page at
    all: it's exactly the `d` query param, base64-encoded (`d=QzRyRW1qN2Yv` decodes
    straight to `C4rEmj7f/`), so `get_download_options` decodes it directly and
    builds the antupload url itself, skipping `/download.php` entirely. Resolving
    that url to actual bytes (antupload needs a session cookie + Referer, see
    `infra/antupload.py`) is `DownloadService.download`'s job, not the provider's —
    every option comes back with `opens_externally=False` since none of this needs
    a browser or manual captcha-solving.
    Author/series pages: when the query matches an author or series, the search
    results page carries `section.content-current` blocks ("Autores:"/"Series:")
    linking to `/autor/<slug>/`/`/serie/<slug>/`, which share the search page's
    `article.card` markup. Plain `search` merges *all* of them (text matches + every
    matched author + every matched series — verified live: "isaac asimov" pulls in
    the whole *Isaac Asimov Magazine* series). `search_authors` reads only the
    "Autores:" block, and `get_author_books` walks only one author's page (following
    `a.next.page-numbers`) — what backs `search books --author`.
- **`misflix/infra/`** — technical details behind the ports:
  - `http_client.py` — plain httpx wrapper for sites with no bot protection. Also holds
    `DEFAULT_HEADERS` (the shared User-Agent), imported by `imdb.py`, `antupload.py`,
    and `mediafire.py` instead of each redefining the same dict. `get` retries
    transient statuses (429/502/503/504) up to 3 times with exponential backoff
    (1s, 2s, 4s; `sleep` injectable for tests) — verified live: walking the 9 pages
    of `/autor/isaac-asimov/` back-to-back got a 503 on the last one, which returned
    200 when retried a couple of seconds later.
  - `soup.py` — one helper, `attr(tag, name)`: BeautifulSoup's stubs type every
    attribute as `str | list[str]` (an HTML attribute can in theory be multi-valued,
    like `class`), but every attribute this project reads (`href`, `src`, `style`,
    `value`) is always a single string in practice. Used everywhere a provider does
    `tag["href"]` instead of indexing the tag directly, so that stays true for the
    type checker too.
  - `cloudflare.py` (`CloudflareHttpClient`) — reuses the `cf_clearance` cookie from a
    real Firefox-based browser profile (see `browser_cookies.py`) and replays requests
    with `curl_cffi` impersonating a real browser's TLS fingerprint (plain httpx/OpenSSL
    gets fingerprinted and blocked too). `get` escalates when a request comes back
    challenged: opens the user's real browser (`browser_launch.py`) on the same URL and
    polls the cookie store until a new `cf_clearance` shows up, then retries
    transparently. `try_get` is the non-escalating sibling used to speculatively probe a
    URL (see the ad-locker note above) — same one-shot request, but returns `None` on a
    challenge instead of ever opening a browser, so callers can safely try it before
    deciding whether the manual step is actually needed.
    `DEFAULT_USER_AGENT` is built at import time from `browser_version.py` instead of
    being pinned to a hardcoded string. Verified live (2026-08-12): Cloudflare ties
    `cf_clearance` to the *exact* User-Agent string that solved the challenge, not to
    the TLS fingerprint. With Zen auto-updated to real Firefox 153 and
    `DEFAULT_USER_AGENT` pinned at a stale `Firefox/152.0`/`Firefox/147.0`, every
    `curl_cffi` request kept getting `cf-mitigated: challenge` — even seconds after a
    genuine manual solve, even with the site's own valid session cookies, even though
    the real browser loaded the same page with zero friction at that exact moment.
    First suspected the TLS impersonation profile itself (tried every `firefoxNNN`/
    `chromeNNN` profile `curl_cffi` ships, all failed identically) before finding, via
    web research into `curl_cffi`/Cloudflare bypass reports, that `cf_clearance` is
    commonly bound to IP *and User-Agent*, not the TLS handshake. Confirmed instantly:
    keeping `impersonate` at any reasonable profile but setting the `User-Agent`
    header to the real browser's exact string (`Firefox/153.0`) went straight from
    403 to 200. So `browser_version.detect_firefox_major_version` reads the real
    installed version from Zen/Firefox's `platform.ini` (`Milestone=`) at request
    time — this has to track the real browser, which auto-updates on its own, so
    hardcoding it (as the first, wrong fix attempt here did) breaks again on the next
    Zen update. `DEFAULT_IMPERSONATE`, by contrast, does *not* need to match that
    version — `_newest_firefox_impersonate` just takes whatever's newest in the
    installed `curl_cffi`, since the TLS profile turned out not to be what Cloudflare
    was checking here.
  - `browser_cookies.py` — reads `cf_clearance` (and friends) straight out of the
    Firefox/Zen `cookies.sqlite` for a given domain, copying the db first since the
    browser holds it locked.
  - `browser_cache.py` — `find_cached_responses(url, since)`: the responses the
    browser stored in its HTTP disk cache (`~/.cache/zen|mozilla/firefox/*/cache2/
    entries`) for a URL since a given moment, newest first, body already decompressed
    (zstd/gzip/deflate — `br` is skipped rather than adding a dependency for it).
    Firefox's `cache2` entry format isn't a public API: it's written down in a comment
    at the top of the module, verified live (2026-11-29, format version 4), and
    anything that doesn't parse is skipped instead of raising, which just means the
    caller falls back to the manual paste. It filters by mtime before opening anything
    and reads only an entry's trailing metadata until the URL matches (verified live:
    ~17.5k entries scanned in ~70 ms).
  - `zpaste.py` — `is_zpaste_url`, and `parse_paste_links`: the `<a href>`s inside
    `div#zPaste-links` of an unlocked paste, sorted by `partN`; empty for the locked
    page, which only has the Turnstile form.
  - `browser_launch.py` — opens a URL in the user's real Zen/Firefox binary (never a
    Playwright-controlled one — see above); also used to open an `opens_externally`
    option's page (normally a zpaste paste, see the ad-locker note above) for the
    manual step.
  - `mediafire.py` — scrapes the direct `download*.mediafire.com` link out of
    `#downloadButton`, normally with plain httpx. Mediafire usually isn't behind
    Cloudflare, but verified live (2026-11-29): after several GB downloaded in a row
    from the same IP, the file page redirects to `?action=check` and Cloudflare serves
    a managed challenge there (403 + `cf-mitigated: challenge`) on every retry, while
    the browser passes it on its own. When that happens, the page is fetched again
    through `CloudflareHttpClient` for `mediafire.com` (reusing the browser's
    `cf_clearance`, and opening the browser only if that's stale); the direct
    `download*` links themselves weren't challenged. Raises `MediaFireResolveError` — a
    single exception type regardless of *why* it
    failed (page unreachable, or reachable but the button's missing because the file
    was taken down) — so callers only need to handle one case.
  - `antupload.py` — the host Lectulandia's download buttons funnel through (see
    `providers/lectulandia.py`). Serving the actual file needs two requests tied
    to the *same* session: a GET on `/file/<code>/` (to pick up a session cookie)
    followed by a GET on the `#downloadB` link scraped from that page, sent with a
    `Referer` pointing back at `/file/<code>/` — verified live, the cookie or the
    Referer alone each get a redirect back to `/file/<code>` instead of the file.
    Because of that, `download()` doesn't just resolve a url for the generic
    downloader to fetch separately the way `mediafire.resolve_direct_url` does:
    it opens one `httpx.Client` (which persists cookies across calls on its own)
    and streams the response straight to disk itself, wrapping any failure
    (page down, button missing, stream cut short) into `AntuploadResolveError` —
    `DownloadService.download` special-cases `is_antupload_url(option.url)` to
    call this instead of the plain `HttpxDownloader`.
  - `imdb.py` (`resolve_title`) — looks up a scraped movie title in IMDb's public
    autocomplete endpoint (no API key, no bot-check) to get the canonical title/year
    for `resolve_folder_name`. The endpoint isn't ranked by relevance, so when the
    scraper already knows the year, matches at that year (or ±1) are preferred over the
    "most popular" one before falling back to picking by IMDb rank.
  - `archives.py` — extracts the downloaded `.rar` (via the `unrar` binary,
    `-pzonaleros`, pointed only at the first `.partN.rar` volume so it chains the rest
    itself — passing every volume as a separate arg makes unrar treat each as its own
    archive and fail) and flattens the result: `flatten_video` keeps the single largest
    video file for a movie/episode (renamed to match the folder), `flatten_all_videos`
    keeps every video for a season pack (original names kept). Deletes the `.rar` parts
    only after confirming a video was actually extracted and moved. Both `touch()` the
    final video after moving it — verified live: `unrar` restores the mtime stored inside
    the `.rar` on extraction (the uploader's original date, sometimes years old), and this
    setup's Jellyfin instance (see the top-level `~/misflix` docker-compose stack) falls
    back to a file's mtime as its "date added" when nothing else says otherwise, so an
    un-touched video would silently never show up as newly added.
  - `downloader.py` — streaming download with a progress callback; wraps any
    `httpx.HTTPError` (dead link, connection cut mid-stream, etc.) into `DownloadError`
    and leaves the partial file on disk, so a retry resumes it with a `Range` header
    instead of starting over.
  - `net_errors.py` — `describe_link_error(exc)`: a short Spanish reason for a failed
    download ("el servidor negó el acceso (403)", "se cortó la conexión", ...), found by
    walking the exception chain down to the httpx/curl_cffi cause. The raw text of those
    exceptions is English, with the full URL and a link to MDN — that's what used to be
    printed when Mediafire started answering 403 (verified live). Re-exported from
    `download_service.py` for `cli/download.py`'s `run_with_retry`.
  - `filesystem.py` — filename sanitizing, dir creation, and `part_number` (extracts the
    `partN` number from a filename or url — shared by `archives.py`, for sorting `.rar`
    volumes, and `ui/prompts.py`, for sorting pasted links).
- **`misflix/ui/`** — terminal presentation. Everything prints through one shared
  console, `theme.console`, built with `theme.THEME`: the SynthWave '84 palette of the
  user's own Kitty (`~/.config/kitty/kitty.conf` — pink `#ff7edb`, cyan `#36f9f6`,
  yellow `#fede5d`, red `#fe4450`, lavender `#9d8bca`, gray `#848bbd`) behind semantic
  styles (`pregunta`, `aviso`, `error`, `exito`, `pista`, `borde`, `encabezado`,
  `numero`...) instead of loose color names. Named colors were misleading there:
  Rich's "blue" is that terminal's ANSI blue, the dark purple `#614d85`, nearly
  invisible on its `#2a2139` background (it was the MEDIAFIRE host color), and "green"
  was the same cyan as "cyan". Rich's own styles (progress bars, spinner, rules, table
  titles) are themed too, and its automatic highlighting is off so numbers and paths
  inside messages don't get colors from outside the palette. Titles, authors, option
  labels, paths and typed queries are passed through `rich.markup.escape` before
  going into markup: Rich read a lowercase bracketed word as a style tag, so a title
  like "Peli [latino]" showed up as "Peli ", and one containing "[/red]" crashed the
  render (verified live). `cli/app.py` applies the
  same palette to Typer's help screen through `typer.rich_utils`' `STYLE_*`
  constants, since Typer draws it with its own console. `banner.py` is the menu's
  start screen: the "MISFLIX" block logo and a braille Snorlax (the user's own
  drawing), each with a vertical gradient of palette colors (`gradient_text`/`blend`),
  side by side when the terminal fits both (104 columns), stacked when it doesn't, and
  just the name when not even the logo fits. `views.py` and `prompts.show_cover` render
  covers via `image_render.CoverRenderer.render_grid`, which lays cards (a `rich`
  renderable + its cover) out in a real grid using Kitty's `--place` placement and
  cursor-position queries (`\x1b[6n`) to know where each row starts, falling back to a
  simple stacked list when there's no interactive tty or no `kitten` binary. Covers
  served from a Cloudflare-protected repo can't be handed to `kitten icat` as a bare URL
  (it does its own unauthenticated fetch and gets a 403), so callers pass a
  `fetch_bytes` callback (built from the provider's own HTTP client) and `CoverRenderer`
  writes the bytes to a temp file for `kitten` instead. `render_grid`'s `image_width`/
  `image_height` box is sized for a movie/series poster (~2:3 portrait — verified live:
  400x570); an episode's own cover on zona-leros is a landscape screenshot-style
  thumbnail instead (~3:2 — verified live: 307x207), so `show_cover(..., landscape=True)`
  (used only for a single episode's own card, in `_download_episodes_batch`) passes a
  wider/shorter box instead of the portrait default. `render_grid` positions every row
  with absolute cursor coordinates computed up front (via `_ensure_fresh_top`) instead of
  letting the terminal scroll row by row, because an image placed with `--place` is
  pinned to a fixed screen row and does *not* scroll along with new text (see
  `_ensure_fresh_top`'s own docstring) — so a row that lands beyond the terminal's actual
  height doesn't appear "further down after scrolling" the way plain text would: it gets
  clamped on top of whatever was already drawn, unreadable. Verified live with a search
  that matched several results with long titles/ids: rows past the first two overlapped
  into a garbled mess. Because of that, `render_grid` checks, before drawing each row
  (after the first, which always gets drawn even if it doesn't fully fit — better a
  clipped row than a blank screen), whether it fits in what's left of the real terminal
  height (`_terminal_rows`, `os.get_terminal_size().lines`) and stops there instead of
  continuing to write off-screen coordinates; it returns how many cards it actually
  drew, starting the count from whichever slice of `cards` the caller handed it (see
  below). `views.show_results(results, fetcher_for, start=0)` renders `results[start:]`
  — as many as fit — labeling each card with its *absolute* position in `results`
  (`start`+offset+1, not its position within the page), and returns the half-open
  `[start, end)` range it actually drew (not a truncated list) so a search with more
  matches than fit on screen can be paged instead of just losing the rest: the caller
  (`cli/search.py`'s `_search_loop`) keeps the full `results` and re-invokes
  `show_results` with `start=end` when the user asks for more (see above), and only
  ever lets a typed number resolve to something within the last-drawn `[start, end)` —
  a number for a result that isn't currently on screen (whether cut off this page or
  on a different one) isn't silently misread as picking whatever `results` happens to
  have at that index; it falls through to "not a valid number" and is treated as a new
  search query instead, same as any other out-of-range input. Cards show the kind in
  Spanish (`labels.kind_label`: Película/Serie/Libro, also on `show_cover`) and no
  longer the internal id, which only `misflix download` needs. Every numbered list
  (`_prompt_choice`, behind `choose_option`/`choose_season`/`choose_episode`/
  `choose_author`/`choose_series_mode`/`choose_from_list`) takes Enter to go back and
  returns `None`, which each caller handles (back to the previous step; in a batch, that
  item is skipped) — before, Ctrl+C was the only way out of a list, and it ended the
  whole command; a single option or season is picked without asking. `confirm` replaces
  `typer.confirm` (Spanish `[S/n]`, accepting s/sí/n/no) and `ask_text`/`ask_number`
  replace `typer.prompt` (Spanish validation messages; Enter goes back). `prompts.py`
  drives the interactive flow: `choose_option` (and `option_host`, extracting just the server name
  from a label like `"MEGA (1080p)"`, reused by the batch flow to stick to one
  preferred host), `choose_series_mode`/`choose_season`/`choose_episode` for series
  (`choose_series_mode` always offers all of `season_pack` — only when packs
  exist —, `season_batch`, `series_batch`, `episode`), `confirm_batch_download` (asked
  once before a batch loop, not per episode), `confirm_download` vs.
  `confirm_open_externally` + `wait_for_browser_links` (polls a `check` callback —
  the browser-cache capture above — under a spinner; Enter, or pasting links anyway,
  hands over to the manual step) + `collect_direct_links` (paste-all, auto-sorts by the
  `partN` in the filename; disables Kitty's bracketed-paste wrapping while reading so a
  multi-line paste doesn't interleave with the prompt) and `progress_bar` (per-part rich
  progress).
- **`misflix/config/settings.py`** — reads `MISFLIX_MOVIES_DIR` / `MISFLIX_SERIES_DIR` /
  `MISFLIX_BOOKS_DIR` (see `.env.example`) via `python-dotenv` from the repo's `.env`
  (when running from source; it wins) and from `~/.config/misflix/.env`
  (`$XDG_CONFIG_HOME`): the installed `misflix` lives in uv's tool folder, with no repo
  around it, so that is the file it reads. Neither overrides real environment variables
  (e.g. the systemd unit's). `config show` lists which `.env` files were read, and
  `subs run RUTA` refuses a path outside the configured library instead of silently
  evaluating nothing. It also resolves
  `state_dir` (`$XDG_STATE_HOME/misflix`, default `~/.local/state/misflix`: the
  backups of replaced `.srt`, the one-pass-at-a-time lock, and the SQLite fallback
  DB) and `database_url` (`MISFLIX_DATABASE_URL`, the PostgreSQL DB — see "Base de
  datos" below; kept out of the dataclass `repr` so the password never gets printed)
  and `cache_dir`
  (`$XDG_CACHE_HOME/misflix`: regenerable per-video sync references and downloaded
  subtitle archives).
  `download.run_download_flow` picks between them based on `media.kind` — no
  destination prompt anymore.

## Descarga de series (`core/services/series_download.py`)

El flujo de series (pack de una temporada o de varias, episodios sueltos o en lote) vive
en el núcleo, sin prompts, para que lo usen igual la terminal y el centro de mando.
`SeriesDownloader(provider, serie, ui, tracker, series_dir)` tiene `plan()` (temporadas con
pack y episodios), `season_packs(temporadas)` y `episodes(episodios)`. Todo lo que antes
preguntaba o mostraba la terminal pasa por el `Protocol` `DownloadUI`: elegir opción,
progreso de un archivo o de sus partes, links que deja el navegador (zpaste), reintentar
cortes de red, avisos. `cli/download.py` lo implementa con Rich y prompts (`TerminalUI`) y
conserva las confirmaciones de lote y el corte prolijo con Ctrl+C. Reglas que no cambian:
un episodio siempre termina en `<Serie>/Season NN/<Serie> - SxxEyy.ext`; lo ya bajado se
salta (una temporada completa, antes de abrir el navegador); el servidor elegido en el
primer item se reusa en el resto; cada .rar de un pack se baja y se extrae por separado.

## Subtítulos en español (`misflix subs`)

Mantiene subtítulos en español para la biblioteca: detecta qué videos los
necesitan, **verifica** los `.srt` que ya hay (muchos se bajaron a mano y nunca se
revisaron), corrige los desfasados y baja de subdivx los que faltan. Corre en
segundo plano como servicio de systemd de usuario (`misflix subs install-service`
→ `misflix subs daemon`). Bazarr (que ya corre en el stack) no sirve para subdivx:
su provider `subx` depende de una API de terceros con api key, la web tiene
Cloudflare, y los subtítulos vienen en `.zip`/`.rar` (a veces packs con un `.srt`
por episodio) — ver `docs/DECISIONS.md`.

### Flujo por video (`SubtitleService.process`)

1. `ffprobe` (cacheado en SQLite por size+mtime). Se **salta** si tiene audio en
   español, una pista de subtítulos en español no forzada, o el nombre lo dice
   ("CASTELLANO", "SUBTITULADO ESPAÑOL", "DUAL"). El idioma de una pista sale del
   tag **o del título**: verificado en vivo, en The Big Bang Theory hay pistas
   `und` tituladas "Latino"/"Inglés" (`core/subtitles/media.py`).
   Si los metadatos no lo dicen, antes de leer el video entero se **escucha y se
   mira** (`infra/spanish_detection.py`, `core/subtitles/detection.py`, cacheado
   en la tabla `detections`):
   - **Whisper**, solo sobre pistas de audio **sin etiqueta de idioma** (a un
     `eng`/`jpn` se le cree). Fedora empaqueta whisper.cpp solo como librería
     (`libwhisper.so`, sin CLI — verificado en vivo), así que se llama con
     `ctypes` desde `infra/whisper_lid.py`, **en un proceso aparte y en CPU**:
     el backend HIP del paquete tira SIGFPE en la RX 5700 XT (gfx1010, sin
     soporte de ROCm) y con `HSA_OVERRIDE_GFX_VERSION` se cuelga. Modelo
     multilingüe "base" (se baja una vez a `cache_dir/subs/whisper/`), ~10s por
     fragmento de 25s (la librería de Fedora no usa AVX2). Empieza con 2
     fragmentos y agrega de a uno hasta 5; gana el idioma con ≥2 votos
     confiables (p ≥ 0.75) y sin empate — en tramos sin diálogo Whisper
     "alucina" idiomas (Kill the Jockey: japonés al 88% sobre música).
   - **Tesseract** (`-l spa`, salida TSV, solo palabras con confianza ≥ 60) sobre
     la franja inferior central de hasta 20 fotogramas, binarizada (texto claro
     → negro), cortando apenas hay texto suficiente.

   **Verificado en vivo** sobre los 15 videos de la biblioteca sin subtítulo de
   referencia y con audio estéreo: Kimetsu no Yaiba T3 (10 episodios, audio
   `jpn` bien etiquetado) → subtítulos en español quemados; The Aviator, Osmosis
   Jones, Project Almanac, Ratatouille (pistas sin idioma) → doblados; Kill the
   Jockey → hablada en español. Controles: House S01E01 y Tokyo Godfathers →
   necesitan subtítulos. Los fragmentos y fotogramas se buscan con `-ss` antes
   de `-i` (no se lee el archivo entero); los fotogramas se decodifican con
   `-hwaccel auto` (con `mesa-va-drivers` de Fedora VAAPI no decodifica
   H.264/HEVC y ffmpeg vuelve solo a la CPU). Sin esas herramientas la detección
   se saltea; si se instalan después, los videos evaluados sin ellas se
   reevalúan (columna `detected`).
2. **Referencia de sincronía**, extraída en una sola lectura del archivo con
   `ffmpeg -vn` (nunca decodifica video: no hay trabajo para la GPU) y cacheada en
   `cache_dir/subs/referencias/`:
   - la pista de subtítulos de texto en otro idioma (preferida: ya está
     sincronizada con *ese* video; en House viene el inglés incrustado);
   - y los niveles RMS cada 50ms del **canal central** (FC) del audio, donde va
     el diálogo en 5.1/7.1 sin música ni efectos (`infra/media_probe.py`,
     `core/subtitles/speech.py`). Verificado en vivo: leer el archivo tarda
     ~45-85s por episodio de 45min en el disco NTFS (casi todo I/O; corre con
     `ionice -c3`/`nice 19`).
3. **Verificación de los `.srt` en español existentes** (el idioma se detecta por
   contenido, el nombre no es confiable — en House había `.hi.srt` que eran de
   *Safe House*): sincronizado → se deja; desfasado → se corrige en el mismo
   archivo (el original va a `state_dir/subs-respaldo/<fecha>/<ruta>`); de otro
   episodio/serie según el subtítulo de referencia → se mueve al respaldo;
   dudoso, o "no coincide" según la voz sola → se deja (la voz descarta el 14% de
   los correctos: alcanza para confirmar, no para sacar un archivo). Un
   `.es.dudoso.srt` que ahora verifica pasa a ser el `.es.srt`. Si no queda
   ninguno bueno, antes de ir a subdivx se re-verifican los que una pasada
   anterior mandó al respaldo por "no corresponder" y se restauran los que la
   verificación actual no descartaría (verificado en vivo: la versión 1 de la
   verificación dejaba que la voz, como segunda opinión, descartara 48
   subtítulos correctos de House que el subtítulo inglés daba como dudosos).
4. Si no quedó ninguno bueno, **subdivx**: busca `"<titulo> SxxEyy"` y
   `"<titulo> SxxE01"` (ahí aparecen los packs "S01E01-11"), o
   `"<titulo> <año>"` para películas; filtra por título normalizado + episodio
   (o por IMDb en películas, que subdivx casi siempre trae); ordena por parecido a
   la versión local (`core/subtitles/matching.py`); prueba hasta 6 candidatos no
   probados antes y escribe el primero que verifica como `<video>.es.srt`. Si
   ningún candidato del episodio exacto verifica, repite con los del episodio
   anterior y el siguiente (hasta 6 de cada uno): la numeración de la
   biblioteca (TVDB) y la de subdivx (la de la emisión) se corren en uno cuando
   un episodio doble cuenta como uno en una y como dos en la otra. Verificado en
   vivo en House T6: "Broken" es E01+E02 en la biblioteca y un solo E01 en
   subdivx, así que el "S06E03" de subdivx es *The Tyrant* y el E03 local es
   *Epic Fail*. El verificador descarta los vecinos que no son; un pack se
   prueba una vez por numeración (`<id>@S06E02` en la tabla de intentos). Si
   ninguno verifica pero hubo uno dudoso y el video no tiene nada en español, lo
   escribe como `<video>.es.dudoso.srt` (visible en Jellyfin, marcado) y el
   video queda `dudoso`. El
   detalle de `no_encontrado` distingue "subdivx no tiene subtítulos de este
   episodio" de "ninguno de los N candidatos verificó".
5. Estado en la base de misflix (PostgreSQL, o el SQLite `state_dir/subs.db` sin
   `MISFLIX_DATABASE_URL`; `infra/subtitle_store.py`, ver "Base de datos"): estado por
   video, candidatos probados (no se rebajan), búsquedas cacheadas 3 días y
   registro de cada archivo escrito/respaldado/restaurado (`misflix subs
   status`). `no_encontrado`/`dudoso` se reintentan a los 7 días; `pendiente`
   (subdivx bloqueado) a la hora; un video se reevalúa si cambia el archivo o sus
   `.srt`. Videos e intentos guardan con qué versión de la verificación se
   evaluaron (`VERIFIER_VERSION` en `core/subtitles/sync.py`): al subirla, los
   `dudoso`/`no_encontrado` se reevalúan en la pasada siguiente y los candidatos
   que fallaron se vuelven a verificar (la descarga ya está en caché).

### Revisión a mano (`SubtitleReview`, `open_review`)

Para decidir lo que la verificación deja dudoso (lo usa el centro de mando): `review`
junta el estado, los candidatos probados (`SubtitleStore.attempts`), los cambios del
video (`SubtitleStore.actions`), los archivos presentes y los respaldos restaurables.
`accept` renombra el `.es.dudoso.srt` a `.es.srt` (el `.es.srt` anterior, si había, va
al respaldo) y deja el video `ok` con la firma de sus .srt al día, así la pasada
siguiente no lo reevalúa. `reject` manda el dudoso al respaldo y lo deja
`no_encontrado` con el plazo normal de reintento (el candidato ya figura como probado:
no se repite). `retry` borra el plazo de reintento de un video sin resolver. `restore`
copia un respaldo de ese mismo video a su lugar si el original no existe (la pasada
siguiente lo revisa, porque cambiaron sus .srt). Todas toman el candado de las pasadas
y fallan con `ReviewError` si hay una en curso; solo actúan sobre videos de la base.

`preview` muestra lo necesario para decidir sin abrir el video: el veredicto contra la
referencia que una pasada ya dejó en la caché (`~/.cache/misflix/subs/referencias/`;
nunca extrae nada), el desfase típico (mediana de la alineación), un consejo en una frase
y una muestra de líneas repartidas por el video, cada una con la línea de referencia más
cercana (±4 s) y si hay voz en ese momento. `adjust` aplica esa alineación cuando el
veredicto es `corregible`: el resultado queda como `.es.srt`, el original va al respaldo
y el video queda `corregido`.

### Sincronía y verificación (`core/subtitles/sync.py`)

Alineación por tramos: cada línea de diálogo recibe un desfase elegido entre
candidatos (picos del histograma de diferencias de inicios, global y por
ventanas), con programación dinámica que cobra una penalización por cada corte
y prohíbe saltos de más de 20s entre tramos; se prueban además las conversiones
de framerate típicas (25 ↔ 23.976 ↔ 24). Esto corrige los subtítulos hechos para
otra versión (cortes comerciales de HDTV, escenas de más/de menos), que un
desfase constante no arregla.

El veredicto (`sincronizado` / `corregible` / `dudoso` / `no_coincide`) compara el
puntaje tras alinear contra un **modelo nulo**: el mismo subtítulo invertido en el
tiempo, alineado igual. Contra subtítulo de referencia la métrica es qué fracción
de inicios cae a ≤0.3s de un inicio de la referencia; contra audio, qué fracción
de inicios cae junto a un *arranque* de voz (la alineación contra audio optimiza
cobertura, pero esa métrica sola se dejaba engañar).

La decisión es por **significancia**: cuántas desviaciones estándar del azar
separan el puntaje del nulo (`SyncReport.significance`, varianza binomial
`2p(1−p)/n` con `p` el acierto del nulo y `n` las líneas). Coincide desde 6
desvíos con al menos +0.10 de diferencia; por debajo de 3 desvíos, no coincide;
entre ambos, dudoso. **Calibrado en vivo** con 1322 pares reales (House y Better
Call Saul con subtítulo inglés incrustado contra subtítulos de subdivx en caché:
del mismo episodio, de otros de la misma temporada —los vecinos comparten el
resumen "previamente en..."— y de otra serie), 500 de ellos también contra la
voz, más los mismos recortados a 25–200 líneas:

| | otro episodio/serie | correctos |
|---|---|---|
| contra el subtítulo inglés (971 negativos) | ≤ 2.5 desvíos; 3 casos de 2.6–4.4, todos el subtítulo de 2 horas del estreno doble de House T6 contra otro episodio; hasta 3.5 recortados a 25–100 líneas | 6 … 35 desvíos (subidas de 2009 sincronizadas a mano: +0.12 … +0.60) |
| contra la voz del canal central (381 negativos) | ≤ 2.2 desvíos | mediana 9; 14% indistinguible del azar |

El umbral fijo anterior (coincide desde +0.30) rechazaba un tercio de los
correctos sincronizados a mano y a la vez quedaba cerca de lo que un subtítulo
corto de otro episodio saca por azar (+0.24 con 25 líneas). La corrección contra
audio coincide con la de referencia (desfase −0.15s vs −0.14s; con cortes,
91–100% de las líneas a ≤0.3s de la posición correcta). Las líneas que no son
diálogo (`[música]`, ♪, créditos del uploader) no participan de la alineación;
los créditos además se sacan del archivo final.

### Módulos

- `core/subtitles/` — lógica pura, sin red ni disco: `srt.py` (parseo
  tolerante/escritura, codificaciones cp1252/UTF-16), `text.py` (diálogo vs
  ruido, créditos, idioma por palabras frecuentes), `speech.py`, `sync.py`,
  `matching.py`, `media.py` (reglas sobre pistas).
- `core/services/subtitle_service.py` — orquestación (compone `infra/` directo,
  pide candidatos al `SubtitleProvider`).
- `providers/subdivx.py` — `SubtitleProvider`. **Verificado en vivo**: Cloudflare
  Managed Challenge igual que zona-leros (usa `CloudflareHttpClient`, ahora con
  `post()` y un callback `on_challenge` para notificar antes de abrir el
  navegador). La búsqueda es un POST a `/inc/ajax.php` con `tabla=resultados`,
  `buscar<versión>` (`#vs` de la home, "v4.53" → `buscar453`) y un `token` de
  `/inc/gt.php?gt=1`; todo funciona sin sesión. Descarga:
  `/descargar.php?f=1&id=<id>` → `.zip`/`.rar` con el nombre en
  `Content-Disposition`. Pedidos espaciados ≥1.5s.
- `infra/archives.py` `extract_subtitle_archive` — `.zip` con `zipfile`, `.rar`
  con `unrar e` (el `7z` de Fedora no trae el códec RAR, verificado en vivo),
  anidados hasta 3 niveles, siempre *planos* (sin rutas: nada escapa del destino).
- `infra/library.py` — recorre la biblioteca, lee `movie.nfo`/`tvshow.nfo`
  (título original + traducido + IMDb: "House" en disco es "House M.D." en
  subdivx) y lista los `.srt` de al lado.
- `infra/media_probe.py`, `infra/subtitle_store.py` (sobre la base de misflix, ver "Base
  de datos"), `infra/notify.py`
  (`notify-send`, para el proceso en segundo plano).
- `cli/subs.py` + `ui/subtitles.py` — `run [RUTA] [--force] [--no-download]`,
  `daemon`, `status [RUTA] [--todos]`, `sync VIDEO SRT`, `install-service`.
  El daemon hace una pasada cada 15 min (NTFS vía `fuseblk` no da eventos de
  inotify, se hace polling; con las cachés, una pasada sin trabajo es casi
  gratis). Si subdivx queda bloqueado por Cloudflare, sigue verificando lo
  existente sin descargas y espera 1h, 2h, 4h… (tope 8h) antes de volver a abrir
  el navegador. Nunca corren dos pasadas a la vez: `run()` toma un `flock`
  exclusivo sobre `state_dir/subs.lock` (`infra/process_lock.py`); si ya lo
  tiene otro proceso (el servicio, o un `misflix subs run` manual), no hace
  nada y devuelve `busy` — el manual avisa y sale, el daemon reintenta en el
  próximo intervalo. Al terminar una pasada con trabajo, el log dice cuántos
  videos evaluó y en cuánto es la próxima.
- Avisos de escritorio del daemon (`_PassNotices` en `cli/subs.py`, vía
  `notify-send`): `run(on_result=...)` entrega cada video con su estado de
  antes (None si nunca se evaluó) y el de después. Un video nuevo avisa apenas
  se termina con él ("Subtítulo listo — House 6x03", "Sin subtítulo por ahora
  … se vuelve a intentar el 29/11"), hasta 5 por pasada. Lo demás que cambió
  los subtítulos (bajados, resincronizados, restaurados, dudosos nuevos) y los
  nuevos que pasaron el tope van en un solo aviso al final, con nombres si son
  hasta 3. Un video que se reevalúa y queda igual no avisa.

## Base de datos (`infra/sql.py`, `MISFLIX_DATABASE_URL`)

- **Motores:** con `MISFLIX_DATABASE_URL` configurada (la deja `~/.config/misflix/.env`,
  con permisos 600), todo vive en PostgreSQL: la base `misflix` del contenedor
  `lab-postgres` (`~/labs/databases`). Sin ella, en el SQLite de siempre,
  `state_dir/subs.db`, que es lo que usan los tests. `open_database` elige.
- **Un solo SQL:** los stores escriben sus consultas una vez, con placeholders `?`, contra
  el `Protocol` `Database` de `core/ports.py` (`transaction()` → `Connection.execute`).
  `infra/sql.py` tiene las dos implementaciones (`SqliteDatabase`: una conexión por
  operación, en modo WAL; `PostgresDatabase`: una persistente con lock, que se reabre
  si se cayó) y lo que cambia entre motores: `create_schema` (tipos `{id}`/`{real}`/
  `{bigint}` y columnas agregadas después), `upsert_sql` y la conversión de `?` a `%s`.
  Las filas llegan como `tuple[object, ...]` y se convierten con `as_text`/`as_int`/
  `as_float`, que fallan si el tipo no es el esperado.
- **Tablas:** las seis de subtítulos (`videos`, `detections`, `probes`, `attempts`,
  `searches`, `actions`) y `downloads` (`infra/download_store.py`).
- **Registro de descargas:** `core/services/download_tracking.py`. La CLI (y el centro de
  mando, con `origin="web"`) envuelve cada descarga en `DownloadTracker.begin(...)`,
  un `TrackedDownload` usado como context manager: anota la parte y los bytes vía
  `wrap_factory`/`wrap_callback` (como mucho una vez por segundo, salvo al completar
  una parte), el error de cada intento fallido con `note` (lo llama `run_with_retry`
  por su `on_error`), y termina como `completa`, `fallida` (`gave_up` deja el último
  error), `interrumpida` (Ctrl+C) o `cancelada`. Si la base falla, se avisa una vez y la
  descarga sigue sin registrarse: nunca la corta. `cli/download.download_tracker()` es el
  rastreador del proceso; `tests/conftest.py` lo reemplaza por uno que no registra, para
  que ningún test toque la base real.
  Cada registro guarda también la ficha de lo que se bajó (`media_id`, `cover_url`,
  `year`, `author`, `synopsis`), para que el historial muestre la portada del repo sin
  esperar a Jellyfin ni a Calibre. `SeriesDownloader` usa `tracker.within(serie)`: cada
  episodio o pack queda con la portada, el año y la sinopsis de la serie.
- **Migración y estado:** `misflix db` (`cli/db.py`, sobre `core/services/storage_service.py`):
  `estado` muestra el motor y las filas por tabla; `migrar` copia todo del SQLite a
  PostgreSQL (se niega si el destino tiene datos, salvo `--reemplazar`) y ajusta los
  contadores de ids. Verificado en vivo el 2026-11-29: 7.100 filas idénticas.
- **Test contra PostgreSQL real:** `tests/test_postgres_integration.py`, que se saltea salvo
  que `MISFLIX_TEST_DATABASE_URL` apunte a una base desechable (`misflix_test`).

## Agregar un provider nuevo

Preferir probar el parseo de HTML contra fixtures guardadas (ver
`tests/fixtures/zona_leros/`, `tests/fixtures/lectulandia/`) en vez de contra la red
real (ver `docs/DECISIONS.md`). Si el sitio objetivo resulta estar detrás de
Cloudflare, reusar `infra/cloudflare.py` en vez de recurrir a Playwright — no funciona
contra un Managed Challenge por las razones descritas arriba.

El paquete se instala como script (`project.scripts` en `pyproject.toml`, entry point
`misflix.cli.app:app`) construido con `hatchling` — eso es lo que corre
`~/.local/bin/misflix`.
