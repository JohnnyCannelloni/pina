# Pina

A travel planner for collecting the places you want to go. A trip has
destinations, and each destination has places that you can mark as must-go and pin on a map.

Add a city and Pina fills its map with places from OpenStreetMap. Then ask for
what you want in plain words, you can follow-up as well.
Locally it needs no API keys: Ask Pina runs on Ollama, or on OpenAI with a key.

**Technological Stack:** FastAPI, PostgreSQL, SQLAlchemy, Alembic, React,TypeScript, Vite, Leaflet, OpenStreetMap, and Ollama or OpenAI fot the LLM integration.

## Features

- **Trips.** Plan as many trips as you like, each with optional dates and
  its own destinations. My trips shows each one as a card with a map of its
  destinations, how soon it starts, and what's saved. Every page has its own
  link.
- **Destinations anywhere.** Search for a city, pick the right match, and its
  restaurants, cafés and sights load in the background.
- **A live map.** Places load as you pan. Zoomed out, they're grouped into
  numbered bubbles. Filter by category, and save a place in two taps.
- **Ask Pina.** A chat that turns your request into a search. Results are always real places from the map data.
- **Search by name.** Know the place already? Type part of its name, with or
  without accents. Only places in the map data can be saved, so every saved
  place has real details and a real pin.
- **Place details.** Cuisine, opening hours, website, phone and features like
  outdoor seating or vegan options, wherever OpenStreetMap has them.
- **Photos.** Every place links to its Google Maps page for photos and reviews.
- **Your list.** Saved places with must-go flags, in a list or on the map.
  Places and destinations can be deleted.
- **No signup.** Each browser is a guest with its own trips, starting from a
  demo trip to Lisbon.

## Getting started

You'll need Docker, Python 3.11+, Node 20+ and, for Ask Pina,
[Ollama](https://ollama.com) or an OpenAI API key.

**1. Start Postgres** from the repo root:

```bash
docker compose up -d --wait
```

This creates two databases: `pina` for the app and `pina_test` for the tests.

**2. Set up the backend:**

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
python -m app.places seed Lisbon   # loads lisbon's places for the demo trip
uvicorn app.main:app --reload --port 8000
```

API docs are at <http://localhost:8000/docs>.

**3. Pick a model for Ask Pina.** Without one, Ask Pina still works in simple
search mode (see below).

Locally, with Ollama (the default):

```bash
brew install ollama
brew services start ollama
ollama pull qwen3:8b      # about 5 GB
```

On an M1, `qwen3:8b` answers in about 5 seconds; `qwen3:4b` is faster but a bit
less accurate. Set `LLM_MODEL` in `backend/.env` to change it.

Or with OpenAI, in `backend/.env`:

```bash
LLM_PROVIDER=openai
LLM_MODEL=gpt-6-luna
LLM_API_KEY=sk-...
```

The key stays on the server. The backend won't start with `LLM_PROVIDER=openai`
and no key.

**4. Start the frontend** in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open <http://localhost:5173>. Vite forwards `/api` to the backend, so both need
to be running.

## Guests

There's no signup. A browser's first request creates a guest owner, gives it a
copy of the demo trip ([backend/app/demo_trip.json](backend/app/demo_trip.json))
and sets an httpOnly cookie holding a random token. The database stores only
the token's SHA-256.

- **Privacy between guests.** Every endpoint under a trip or destination checks
  that it belongs to the caller. Someone else's ids answer 404, the same as ids
  that don't exist.
- **The demo trip.** Its saved places are listed by OpenStreetMap id, and their
  names and pins are read from the place cache when the copy is made. If the
  demo city's places are already loaded, the copy is ready at once.
- **Cleanup.** Guests unseen for `GUEST_INACTIVE_DAYS` (14) are deleted with all
  their trips, at startup and with `python -m app.guests cleanup`.
- **Cookies over https.** Set `COOKIE_SECURE=true` in production.
- **Trips from before guests** belong to a "local" owner that's never cleaned
  up. To see them in your browser, open the app once, then run
  `python -m app.guests claim-local`. It moves them to the most recently seen
  guest, which is you.

## Map data

When you add a destination, Pina sends one query to the
[Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API) for named
restaurants, cafés and sights inside the destination's area, and caches them in
Postgres. That includes places mapped as building outlines, such as many
museums. A city usually loads in 10 to 60 seconds, and the map works from the
cache after that.

- **Shared cache.** Places are shared by every destination and guest. Each
  loaded box is recorded in `osm_areas`, so adding a city inside one is instant
  and sends no query.
- **Size limit.** One query covers at most 0.6° per side (about 67 km north to
  south). Larger geocoder areas are trimmed around the city centre when you add
  them. New York City fits.
- **When Overpass is busy.** Pina retries a busy answer (HTTP 429, 502, 503 or
  504) up to three times. If it still fails, the destination shows the error
  with a Retry button, and your own saved places are unaffected.
- **Another instance.** The public instance at overpass-api.de asks for fair
  use. To use a different one, set `OVERPASS_URL` in `backend/.env`.

You can also load places from the command line:

```bash
python -m app.places seed Lisbon Rome   # load cities ahead of time; skips loaded ones
python -m app.places list               # destinations and their place counts
python -m app.places sync 2             # sync one destination
python -m app.places sync --all         # sync every destination
```

## How Ask Pina works

1. The model reads your message and fills in a structured search: category,
   cuisines, features, name hints and area. Its output is constrained to a JSON
   schema, and the cuisines it can pick are the ones that actually exist in your
   destination.
2. A named area like "Alfama" is looked up inside the destination.
3. The search runs against the cached places in Postgres, closest first.
4. The model ranks what was found. It sees up to 20 of the real places (the
   search order, with a small boost for places that have a website, opening
   hours or a cuisine) as compact rows, and picks the 5 to 8 that fit best,
   each with a one-line reason. It can only pick ids it was shown, may only
   use the data it was given (no ratings or prices), and says so in a note
   when nothing fits well. Reasons come in the language of the question.
5. The answer shows Pina's picks first, then the rest of the matches. Every
   place is a row from the database; the model only adds the reasons.
   Follow-up messages send the previous search along to be refined.

If the ranking call fails, or returns no valid pick, the plain search results
are shown instead. Simple search mode skips ranking.

Only [backend/app/llm.py](backend/app/llm.py) talks to a model. Each provider
(Ollama, OpenAI) is one class with the same methods, and `LLM_PROVIDER` and
`LLM_MODEL` pick one, so trying another model is a settings change and adding a
provider is one new class.

**Simple search mode.** If the model fails, takes longer than
`LLM_TIMEOUT_SECONDS` (15 by default) or answers with something unusable, Pina
falls back to keywords: category words like "café" or "museum", the
destination's cuisines, and features like "terrace" or "vegan". An area is used
only when the geocoder knows a place by exactly that name. The chat shows
"Simple search mode" when this happens.

**Usage log.** Every model call is written to the `llm_calls` table with the
provider, model, token counts, latency and outcome.

## Limits and costs

A public link mustn't run up model costs or break OpenStreetMap's fair-use
rules. All the numbers below are settings in
[backend/app/config.py](backend/app/config.py).

- **Answer cache.** The model's understanding of a first question is kept for
  24 hours (`model_cache`), keyed by the destination's area, the question
  (case and punctuation ignored) and the model. Every guest's copy of Lisbon
  shares it, so a popular question costs one model call a day. The search
  itself still runs on every request, so results are always fresh. Follow-ups
  aren't cached. A hit is logged in `llm_calls` as `cache_hit`.
- **Ranking cache.** A ranking is kept for 24 hours (`model_cache`), keyed by
  the question, the search it refines, the model and the exact candidates, so
  the demo's suggested questions are ranked once a day.
- **Daily budget.** Today's spend is estimated from `llm_calls` tokens and the
  model's price (`LLM_INPUT_USD_PER_MTOK`, `LLM_OUTPUT_USD_PER_MTOK`). Above
  `LLM_DAILY_BUDGET_USD` ($1), Ask Pina answers in simple search mode until
  midnight UTC.
- **Rate limits,** counted in Postgres (`rate_events`, with IPs stored hashed).
  Past one, the request gets a 429 with a readable message and `Retry-After`:

  | What | Limit |
  | --- | --- |
  | Ask Pina | 10 a minute and 100 a day, per guest and per IP |
  | Adding a destination | 3 a day per guest, 20 a day across the app |
  | New guests | 50 a day per IP |
  | Place search (`/geocode`) | 30 an hour per IP |

- **Nominatim.** Calls are queued at most one a second, as the public server
  asks.

Expired guests, rate events and cache entries are deleted at startup, or with
`python -m app.guests cleanup`.

## Tests

```bash
cd backend
source .venv/bin/activate
pytest
```

The tests run against `pina_test` with the real migrations, and each one is
rolled back afterwards. The geocoder, the model and Overpass are faked, so the
suite needs no network, Ollama or API key and never touches your own data.

For the frontend:

```bash
cd frontend
npm run typecheck
npm run build
```

GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs both
on every pull request and every push to `main`.

## Deploying

Pina ships as one Docker image ([Dockerfile](Dockerfile)): the frontend is
built, and FastAPI serves it next to the API, so the site is one origin. On
start, [backend/start.sh](backend/start.sh) runs the migrations, then uvicorn
on `$PORT`. If a migration fails, the app never becomes healthy and the host
keeps serving the previous version.

To try the production image locally against your dev database:

```bash
docker build -t pina .
docker run -p 8080:8080 --env-file backend/.env \
  -e DATABASE_URL=postgresql://pina:pina@host.docker.internal:5432/pina pina
```

Then open <http://localhost:8080>.

### On Railway

1. **Project.** New Project, then Deploy from GitHub repo, then pick this repo.
   Railway finds the Dockerfile. Add a **PostgreSQL** service to the same
   project, and put both in the same region.
2. **Variables** on the app service:

   | Variable | Value |
   | --- | --- |
   | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (any `postgres://` URL is converted for psycopg) |
   | `LLM_PROVIDER` / `LLM_MODEL` | `openai` / `gpt-6-luna` |
   | `LLM_API_KEY` | a key from its own OpenAI project, with a monthly budget set there. Mark it sealed. |
   | `COOKIE_SECURE` | `true` |
   | `CLIENT_IP_HEADER` | `CF-Connecting-IP`, when Cloudflare proxies the domain |
   | `USER_AGENT` | `Pina/1.0 (+https://your-domain)` |

3. **Settings** on the app service: healthcheck path `/health`, and **Wait for
   CI** on, so a push to `main` deploys only after the checks pass.
4. **Load the demo city** once, from a shell in the running service:
   `python -m app.places seed Lisbon`. Until then, the first guest's demo
   trip loads Lisbon from Overpass.
5. **Domain.** In Networking, Generate Domain for a `*.up.railway.app` address,
   then add your custom domain. Railway shows a CNAME and a TXT record; add
   both in Cloudflare with the proxy on (orange cloud), and set Cloudflare's
   SSL/TLS mode to **Full** (Full (Strict) doesn't work with Railway). Point
   `www` at the root with a Cloudflare redirect.

After that, merging to `main` deploys. To roll back, redeploy an earlier
deployment from the Railway dashboard; the logs are there too.

**Client IPs.** Rate limits count per IP. Behind Cloudflare, the real address
is in `CF-Connecting-IP`; without a proxy header, uvicorn takes it from
`X-Forwarded-For`. Someone who bypasses the proxy can fake either, so the
per-IP limits only slow abuse down. The daily model budget and the OpenAI
project's own budget are what cap the cost.

## Handy commands

| Command | What it does |
| --- | --- |
| `alembic current` | Show which migration the database is on |
| `alembic downgrade base` | Drop all of Pina's tables |
| `docker compose down` | Stop Postgres and keep the data |
| `docker compose down -v` | Stop Postgres and delete the data |
| `docker exec -it pina-db psql -U pina -d pina` | Open a SQL prompt |

## Project layout

```
backend/
  app/
    routes/        http endpoints, one module per area: trips, destinations,
                   places, nearby (the map), ask_pina
    models.py      database tables
    schemas.py     request and response shapes
    ask.py         ask pina's search and replies
    llm.py         model providers (ollama, openai) and the usage log
    fallback.py    simple search mode, without a model
    overpass.py    the overpass query, parsing and the place cache upsert
    sync.py        background syncing per destination
    geocode.py     nominatim lookups
    guests.py      guest cookies, ownership checks, demo trip, cleanup
    limits.py      rate limits
    model_cache.py reusing model answers (understanding and rankings)
    places.py      the command for loading places: list, sync, seed
    demo_trip.json the trip every new guest starts with
  alembic/         migrations
  tests/
  start.sh         the container's entry point: migrate, then serve
frontend/
  src/
    App.tsx        the routes: my trips, a trip, a destination
    TripsPage.tsx  my trips: the welcome and the trip cards
    TripCover.tsx  a trip card's map
    TripPage.tsx   a trip and its destinations
    AskPina.tsx    the chat
    AskResult.tsx  one answer row: the place, pina's reason, save
    PlaceSearch.tsx  find a place by name
    MapView.tsx    the map
    api.ts         every call to the backend
    useLoad.ts     load data when a page opens
    ...
Dockerfile         the production image
```

## Not built yet

- Review summaries from the web, through a self-hosted SearXNG
- Notes on a saved place, and marking it visited
- Accounts (guests only for now) and sharing
- Itineraries
