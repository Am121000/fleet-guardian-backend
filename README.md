# Fleet Guardian AI: backend

## In plain words

**Fleet Guardian AI is a live control room for a cab fleet.** A cab owner with 10 to 200 cars on Uber, Ola, Rapido or Namma Yatri sees
every cab on a map, gets an early warning before an engine overheats or a tyre fails, sees which drivers need coaching, and learns
which cars and which platform actually earn money, including which car to buy next.

It is built for the **Configure 2026 Mobility Hackathon** on **Condense** (real-time Kafka platform). Telemetry flows through
Condense, our own apps process it there, and a web dashboard shows the result.

> **All data is simulated.** Fares, platform fees, car prices, ratings and city events are invented assumptions, not real
> platform or vehicle data.

![Architecture](docs/architecture.svg)

**Live dashboard:** https://fleet-guardian-frontend.vercel.app/ (sign-in details are in "For the jury" below)

### The three repositories

| Repo | What it does | Runs on |
|---|---|---|
| [fleet-guardian-simulator](https://github.com/Am121000/fleet-guardian-simulator) | Generates the data: cab fleet on Bengaluru roads, trips, city events. Also the enrichment stage that reads Condense's Data Simulator | Condense (custom app) |
| **fleet-guardian-backend** (this repo) | Reads the stream, scores risk, forecasts, tracks trips and profit, serves the API | Condense (custom app) |
| [fleet-guardian-frontend](https://github.com/Am121000/fleet-guardian-frontend) | The dashboard owners and drivers see | Vercel |

### How the data moves
1. Condense's native **Data Simulator** publishes fleet telemetry to a Kafka topic.
2. Our **enricher** (in the simulator repo) reads it, adds fleet and location context, turns the truck packets into cab packets
   (keeping car-relevant signals, dropping truck-only values) and publishes to a second topic. The same app also publishes our
   simulated cab trips and city events.
3. Our **backend** consumes that topic, scores risk, forecasts overheating and fuel, tracks trips and platform fees, and serves a
   REST and WebSocket API through Condense's HTTPS ingress.
4. The **dashboard** on Vercel calls that API and updates live.

---
## For the jury

**Live dashboard:** https://fleet-guardian-frontend.vercel.app/

**Sign in:** username `admin`, password `admin`. This is a demo account only. It is a simple gate in the web page, and there is no real or personal data behind it.

**Live backend check:** open `https://app.condense.io/9aa1b586-85b0-4c0d-a21a-ea0e067460a3/api/health`. A healthy run shows `"status":"ok"`, `"kafka":{"connected":true,"error":null}` and a `received` number that keeps growing.

**The pipeline on Condense** (see `docs/condense-pipeline.png` in the backend repo):

| Step | Name on Condense | What it is | Topic it uses |
|---|---|---|---|
| Input | `fleet-data-simulator` | Condense's own Data Simulator connector | writes `sales_ocean_test_fleet` |
| Transform | `Fleet Data Enricher` | our app, built from the `fleet-guardian-simulator` repo (`SIM_MODE=both`) | reads `sales_ocean_test_fleet`, writes `sales-ocean_fleet_events` |
| Output | `Fleet Guardian Backend` | our app, built from the `fleet-guardian-backend` repo | reads `sales-ocean_fleet_events`, serves the dashboard over HTTPS |

Consumer groups: `sales-ocean_fleet-guardian-enricher` and `sales-ocean_fleet-guardian`.

**How to check it yourself, without any password:**
1. Open the health link above and refresh it twice. `received` should go up each time.
2. Open the dashboard and sign in. The 16 simulated cabs plus 5 cabs from the Condense Data Simulator (`VH-1101` to `VH-1105`, converted by the enricher) move on the map.
3. On any of those cabs, "Details" explains the risk score.

**Not shared here:** the Kafka password and access to our Condense workspace. Nothing in this repository contains a secret; the settings are read from environment variables (see `.env.example`).

**Repositories:** [backend](https://github.com/Am121000/fleet-guardian-backend) · [simulator and enricher](https://github.com/Am121000/fleet-guardian-simulator) · [dashboard](https://github.com/Am121000/fleet-guardian-frontend). All three are MIT licensed.

---

## This repo: the backend

One FastAPI service that ingests vehicle telemetry, cab trips and city events (from Kafka on Condense, or over HTTP), detects
incidents, scores risk, forecasts, predicts maintenance, computes business KPIs, and serves everything over REST and WebSocket.

```
Kafka topic (or HTTP) --> [ this service ] --HTTPS + WebSocket--> dashboard
                              |
                              +--> SQLite (default) or Postgres for history
```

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
`POST /api/contact` takes a question from the dashboard's assistant (`name`, `email`, `message`). It validates and rate-limits (5 per hour per address), stores it, and writes it to the app log. `GET /api/contact` lists them and works only when `API_TOKEN` is set.

`/ingest` (POST), `/health`, `/summary`, `/vehicles`, `/vehicles/{id}`, `/vehicles/{id}/history`, `/incidents`,
`/zones` (GET, POST), `/zones/{id}` (DELETE), `/stations`, `/drivers`, `/drivers/{id}`, `/drivers/{id}/trip`,
`/maintenance`, `/events`, `/report`, `/report.html`, `/timeline`, `/replay`, `/accuracy`, `/alerts/*`, `/scale/*`, and
the WebSocket `/ws`. Interactive docs at `/docs`.

## Tests
`./run.sh test`: 91 tests (2 skipped without Postgres) (engine, forecasts, roads, drivers, geofences, adapter, events, maintenance, trips, report,
CORS and token). `tests/test_postgres.py` runs only when `TEST_DATABASE_URL` points at a disposable Postgres.

## Honest status
* Verified live on Condense (29 Nov 2026): the Kafka consumer is connected and has consumed about 19,000 messages with none
  rejected; the REST API, CORS to the Vercel dashboard and the trip ledger respond correctly.
* Not verified: the alerts producer against a real topic, and Neon specifically.
* Forecast accuracy (road-based simulation, 3 seeds): risk error 4.8 to 5.2 points vs 5.3 to 6.4 for "no change".
* Maintenance and event analysis run on synthetic data, so their numbers describe the simulator, not real vehicles.
* Endpoints are open unless `INGEST_TOKEN` / `API_TOKEN` are set (the demo deployment leaves them unset).

## Deploy on Condense
1. Create the topic `sales-ocean_fleet_events` (Condense only allows names starting with your account prefix).
2. Deploy this repo as a custom app. The `Dockerfile` (python 3.11, `python main.py`) installs dependencies **offline from the
   vendored `wheels/` folder**, because Condense's build machine cannot reach the Python package index.
3. Set these variables: `SOURCE=kafka`, `PORT=8080`, `KAFKA_BOOTSTRAP`, `KAFKA_TOPIC=sales-ocean_fleet_events`,
   `KAFKA_SECURITY_PROTOCOL=SASL_PLAINTEXT`, `KAFKA_USERNAME`, `KAFKA_PASSWORD`, `KAFKA_OFFSET_RESET=earliest`,
   `CORS_ORIGINS=<your dashboard address>`. Optional `BASE_PATH` if the ingress forwards its path prefix.
4. Expose port 8080 with HTTPS. Run **one replica** (vehicle state is held in memory).
5. Check `<ingress>/api/health`: `kafka.connected` should be `true` and `received` should grow.

Road data © OpenStreetMap contributors (ODbL).

## License
MIT. See `LICENSE`.
