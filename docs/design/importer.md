# Link importer

Status: complete. Parsers are tested on fixtures shaped like Mango and Zalando
pages; **not yet run against live shop pages** (they block datacenter IPs).

## Purpose

Turns a product link into an item folder: product photos (up to 3), name,
brand, colour, material, price, plus heuristic attributes. The item is marked
`needs_review: true`. It runs from the home connection; page data can also
arrive pre-extracted from the iPhone share sheet, which avoids bot blocking.

## Public API

- `import_url(catalog, url, payload=None, chromium=None, extra=None) -> ImportResult(url, item, error, existing)`
  - deduplicates by `normalise_url` against existing `source_url`s;
  - `payload` = the share-sheet JSON `{url, title, jsonld[], meta{}, images[]}`.
- `fetch_html(url, chromium)`: plain `httpx` with browser headers, then
  headless Chromium (Playwright, optional extra) if blocked or there's no
  product data.
- `parse_product(html, url) -> ProductInfo`, `extract_parts`, `parse_parts`,
  `parts_from_payload`.
- `download_images(urls, referer, dest, limit=3)`: skips images < 200 px; saves
  JPEG ≤ 1600 px.
- `normalise_url(url)`: keeps only `c`, `color`, `colour`, `size` query params.
- `image_bytes_to_jpeg(data)`: used by the inbox upload route.
- `public_client(**kwargs) -> httpx.AsyncClient`: only connects to public
  internet addresses (see Constraints). `is_public_ip`, `public_address`,
  `check_link`, `browser_request` (the Playwright route handler) and
  `BlockedAddress` belong to the same guard.

## Implementation files

- `src/wardrobe/importer.py`

## Dependencies

- Allowed: `catalog`, `heuristics`, `render.open_image`, `httpx`, `PIL`,
  `playwright` (lazy import).
- Forbidden: `state`, `server`.

## Constraints

- Parsing order: JSON-LD `Product`/`ProductGroup` (walking `@graph`,
  `hasVariant`), then OpenGraph/product meta, then `<title>`, then `<img>`.
- Shop specifics:
  - **Mango**: the colour variant is the `?c=NN` query parameter. Pick the
    JSON-LD variant and the images whose path contains `_NN`.
  - **Zalando**: rewrite `img01.ztat.net` image URLs to
    `imwidth=1200&filter=packshot`.
- `material` holds the fabric type the heuristics recognise (corduroy, wool);
  the page's raw composition goes to `composition`.
- At most 25 links per `import_links` tool call (keeps tool latency sane).
- **Links are untrusted** (they come from chat, where a page or email can
  inject them), so the importer must never reach this machine, the home network
  or the tailnet (SSRF):
  - only `http`/`https` links with a host (`check_link`); `file://` and the
    like are refused before anything runs, so they can't reach Chromium;
  - every connection goes through `public_client`: its httpcore network backend
    resolves the host, refuses it unless **every** address is globally routable
    (`is_public_ip`: no loopback, private, link-local, CGNAT/Tailscale
    `100.64/10`, multicast, IPv4-mapped tricks) and connects to the exact
    address it checked, so DNS rebinding can't swap it. Redirect hops are new
    connections and are checked the same way. `trust_env=False`: an environment
    proxy would connect unchecked;
  - a refusal ends the import with that message; it never falls back to Chromium;
  - headless Chromium makes no connections of its own: every request goes
    through `browser_request` and `public_client`, which follows redirects
    itself and hands the browser only the final response (Chromium follows a
    redirect it is given without asking the route handler). Service workers and
    WebSockets are blocked because they bypass routing.

## Tests

- `tests/test_importer.py`: Mango variant by colour code, Zalando OpenGraph,
  URL normalisation, share-sheet payload import with download mocked, dedupe,
  fetch error reporting, and the network guard: address classification,
  DNS answers that mix public and private, local URLs refused without a browser
  fallback, non-http links, the route handler, and a real-Chromium test where a
  page tries image, `fetch`, iframe and top-level redirects to a 'LAN' server
  (skipped without a Chromium binary).

## Non-goals

- No logging into shop accounts, no scraping of order history, no email
  parsing (dropped in the design discussion).
- No per-shop scraper zoo: add a shop-specific rule only when JSON-LD/OG aren't
  enough (see the `add-shop-parser` skill).
