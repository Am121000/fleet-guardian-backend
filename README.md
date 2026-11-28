# Fleet Guardian: backend

One FastAPI service that ingests vehicle telemetry and city events (from Kafka on Condense, or over HTTP), detects
incidents, scores risk, forecasts, predicts maintenance, and serves the dashboard over REST and WebSocket.

```
simulator --Kafka topic or HTTP--> [ this service ] --HTTPS + WebSocket--> dashboard (separate repo)
                                        |
                                        +--> SQLite (default) or Postgres / Neon for history
```

Related repos: `fleet-guardian-simulator` (data source) and `fleet-guardian-frontend` (dashboard).

## What it does

| Area | Detail |
|---|---|
| Ingest | Condense fleet-telemetry schema (`asset_id`, `speed_kmh`, `gps{}`, ...) and the older flat schema. `event_type: city_event` messages are city events. Kafka consumer or `POST /api/ingest`. Bad messages are rejected and counted, never crash the service. |
| Detection | Overspeed against each road's own limit (OpenStreetMap), counted only when more than 4 km/h over for at least 5 s (`OVERSPEED_TOLERANCE_KMH`, `OVERSPEED_MIN_S`), so brief or marginal speeding is ignored like in real telematics products; geofences (built-in plus drawn at runtime), engine temperature, hard braking (derived, with junction detection). |
| Risk | Explainable 0 to 100 score from incident episodes in a 30 min window, with per-signal caps. |
| Forecasts | Streaming (no training): time to overheat, fuel range and nearest station, risk in 10 min. A backtest ships in `scripts/backtest.py`. |
| Drivers | Scorecards, leaderboard, rule-based coaching tips. Each vehicle is treated as one driver (the feed has no driver id); drivers are numbered after their vehicle (Driver 1 = VH-1001). |
| Maintenance | Per-vehicle trends vs its own baseline: cooling-system drift, tyre leaks (with time to limit), battery decline. Rule-based advisories, not a trained failure model. |
| City events | Upserted by `event_id`; for each, vehicles near the venue and a slowdown index versus the rest of the fleet. Event data from the simulator is synthetic. |
| Trip replay | `GET /api/drivers/{id}/trip`: the path, incidents pinned on it and trip stats, from stored telemetry (default last 6 h). |
| Report | `GET /api/report` (JSON) and `/api/report.html` (printable, Save as PDF). |
| Cab business | `cab_trip` events (started, completed, cancelled) from ride-hailing platforms become earnings, platform comparison (Uber, Ola, Rapido, Namma Yatri), cost and profit KPIs and rule-based recommendations: `/api/business/summary`, `/api/insights`, `/api/trips`. Platform fees, fuel prices, driver pay and fixed costs are **assumptions** in `app/business.py`, overridable with `BUSINESS_CONFIG_FILE`. Trip data comes from the simulator, so it is simulated. |
| Fleet planning | Compares cabs by fuel type (CNG, petrol, diesel, electric), body type (hatchback, sedan, SUV/MPV) and model: profit per cab per day, running cost per km and payback months, with buying recommendations that state their sample size: `/api/fleet/planning`. Purchase prices, servicing cost per km and working days per month are assumptions in the catalogue in `app/business.py` (override with `BUSINESS_CONFIG_FILE`). Payback excludes loan payments. |
| Alerts topic | Critical incidents can be published to their own Kafka topic (`ALERTS_TOPIC`); `/api/alerts/webhook` accepts a Condense HTTP Output connector. |
| Scale test | `./run.sh sim` plus `scripts/loadtest.py`: pipeline throughput from 100 to 10,000 vehicles (processing only, no Kafka or browser). |

## Is the database required?
Live analysis uses in-memory rolling windows (the last 30 min of incidents, minutes of temperature and fuel samples).
The database is only for history: incidents, trip replay, the time machine, forecast accuracy and the report.
Telemetry is kept for `RETENTION_H` hours (default 6) at one row per vehicle every `TELEMETRY_STORE_EVERY_S` (default 2 s),
so a free Postgres never fills. With `DATABASE_URL` empty it uses a local SQLite file.

## Run locally
```bash
./run.sh              # wait for the simulator to POST to /api/ingest (http://localhost:8080)
./run.sh sim          # built-in demo generator, no simulator app needed
./run.sh kafka        # consume the Condense topic (needs .env, see below)
./run.sh check        # verify the Kafka connection
./run.sh test         # tests
```
Then start the simulator (`OUTPUT=http`) and the frontend. `run.sh` creates `.venv` and installs dependencies; if the port
is busy it picks the next one (then update `API_BASE` in the frontend's `config.js`).

## Configuration (environment variables, see `.env.example`)
| Variable | Default | Meaning |
|---|---|---|
| `PORT` | 8080 | port for `python main.py` (Condense: set the exposed HTTP port to this) |
| `SOURCE` | `http` | `http`, `kafka` or `sim` |
| `OVERSPEED_TOLERANCE_KMH`, `OVERSPEED_MIN_S` | 4, 5 | speeding must exceed the limit by more than this and last this long to count |
| `CORS_ORIGINS` | `*` | allowed browser origins, comma separated (set to your frontend URL in production) |
| `INGEST_TOKEN` | empty | if set, `/api/ingest` and the webhook need `Authorization: Bearer <token>` |
| `API_TOKEN` | empty | if set, zone edits, test alerts and scale runs need the token. It is a deterrent, not real auth: the frontend config is visible to anyone who opens the page |
| `DATABASE_URL` | empty | `postgresql://user:pass@host/db?sslmode=require` (Neon). Empty = SQLite at `DB_PATH` |
| `RETENTION_H` | 6 | hours of telemetry kept |
| `KAFKA_BOOTSTRAP`, `KAFKA_TOPIC`, `KAFKA_GROUP`, `KAFKA_SECURITY_PROTOCOL`, `KAFKA_SASL_MECHANISM`, `KAFKA_USERNAME`, `KAFKA_PASSWORD` | | Condense shows SASL_PLAINTEXT + SCRAM-SHA-512, topics and groups must start with your prefix (for example `sales-ocean_`) |
| `ALERTS_TOPIC` | empty | publish critical incidents here |

Credentials only ever come from the environment. `.env` is gitignored.

## API (all under `/api`)
`/ingest` (POST), `/health`, `/summary`, `/vehicles`, `/vehicles/{id}`, `/vehicles/{id}/history`, `/incidents`,
`/zones` (GET, POST), `/zones/{id}` (DELETE), `/stations`, `/drivers`, `/drivers/{id}`, `/drivers/{id}/trip`,
`/maintenance`, `/events`, `/report`, `/report.html`, `/timeline`, `/replay`, `/accuracy`, `/alerts/*`, `/scale/*`, and
the WebSocket `/ws`. Interactive docs at `/docs`.

## Tests
`./run.sh test`: 68 tests (engine, forecasts, roads, drivers, geofences, adapter, events, maintenance, trips, report,
CORS and token). `tests/test_postgres.py` runs only when `TEST_DATABASE_URL` points at a disposable Postgres.

## Honest status
* Verified: the whole pipeline simulator to backend to dashboard over HTTP on a laptop; the Postgres code on a local
  Postgres 16.
* Not verified: the Kafka consumer and alerts producer against a real Condense cluster (tested with fakes only), and
  Neon specifically (SSL and idle-pause handling is written but untested).
* Forecast accuracy (road-based simulation, 3 seeds): risk error 4.8 to 5.2 points vs 5.3 to 6.4 for "no change".
* Maintenance and event analysis run on synthetic data, so their numbers describe the simulator, not real vehicles.

## Deploy on Condense (later step)
Container: `Dockerfile` (python 3.11, `python main.py`). Expose the HTTP port (8080), set `SOURCE=kafka` and the `KAFKA_*`,
`CORS_ORIGINS` and optionally `DATABASE_URL` variables. Run one replica: vehicle state is held in memory.

Road data © OpenStreetMap contributors (ODbL).
