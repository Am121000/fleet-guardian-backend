"""Central configuration. Everything is overridable via environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


@dataclass
class RiskConfig:
    # Detection thresholds
    speed_limit_kmh: float = field(default_factory=lambda: _f("SPEED_LIMIT_KMH", 80))
    overspeed_critical_excess: float = field(default_factory=lambda: _f("OVERSPEED_CRITICAL_EXCESS", 30))
    # Real telematics ignore momentary or marginal speeding: it must exceed the limit by more than the tolerance
    # and stay there for a few seconds before it counts as an incident.
    overspeed_tolerance_kmh: float = field(default_factory=lambda: _f("OVERSPEED_TOLERANCE_KMH", 4))
    overspeed_min_s: float = field(default_factory=lambda: _f("OVERSPEED_MIN_S", 5))
    temp_warn_c: float = field(default_factory=lambda: _f("TEMP_WARN_C", 100))
    temp_critical_c: float = field(default_factory=lambda: _f("TEMP_CRITICAL_C", 110))
    hysteresis: float = field(default_factory=lambda: _f("HYSTERESIS", 3))
    # Harsh braking is derived (the simulator has no such field): speed drop per second.
    harsh_brake_kmh_per_s: float = field(default_factory=lambda: _f("HARSH_BRAKE_KMH_PER_S", 15))
    harsh_brake_cooldown_s: float = 10

    # Scoring: points per incident episode, with a cap per signal (prevents double-counting
    # and runaway scores). Only incidents inside the window count.
    window_s: float = field(default_factory=lambda: _f("RISK_WINDOW_S", 1800))
    overspeed_base: float = 8
    overspeed_per_excess_kmh: float = 1 / 3   # extra points per km/h above limit at peak
    overspeed_max_per_episode: float = 20
    overspeed_cap: float = 40
    geofence_per_episode: float = 15
    geofence_cap: float = 30
    temp_warn_points: float = 10
    temp_critical_points: float = 20
    temp_cap: float = 30
    brake_per_episode: float = 6
    brake_cap: float = 18
    repeat_threshold: int = 4      # total episodes in window that triggers the repeat bonus
    repeat_points: float = 10


@dataclass
class ForecastConfig:
    """Streaming forecasters: no batch training, state updates on every event."""
    horizon_s: float = field(default_factory=lambda: _f("FORECAST_HORIZON_S", 600))
    temp_window_s: float = 90          # rolling window for the engine-temperature trend fit
    temp_min_rate_c_per_min: float = 0.5
    temp_min_significance: float = 3.0  # slope must be >= 3 standard errors from zero
    temp_eta_max_s: float = 900         # only warn about overheating within 15 minutes
    rate_tau_s: float = 900             # decay time constant for incident-rate estimates
    pool_strength: float = field(default_factory=lambda: _f("POOL_STRENGTH", 3.0))  # pseudo-observations of the fleet rate
    fuel_window_s: float = 180
    fuel_low_pct: float = field(default_factory=lambda: _f("FUEL_LOW_PCT", 25))
    log_every_s: float = 10             # forecast snapshots kept for replay and backtesting
    forecast_refresh_s: float = 0.0     # recompute a vehicle's forecast at most this often (0 = every event)
    temp_sample_s: float = 2.0          # temperature/fuel samples kept for trend fits (memory and CPU at scale)
    fuel_sample_s: float = 5.0


@dataclass
class Settings:
    source: str = field(default_factory=lambda: os.getenv("SOURCE", "http"))  # http | kafka | sim (built-in demo/scale test)
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "fleet.db"))
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))   # postgresql://... (e.g. Neon); empty = SQLite
    retention_h: float = field(default_factory=lambda: _f("RETENTION_H", 6))            # telemetry kept this long
    cors_origins: str = field(default_factory=lambda: os.getenv("CORS_ORIGINS", "*"))   # comma separated, e.g. https://app.vercel.app
    api_token: str = field(default_factory=lambda: os.getenv("API_TOKEN", ""))          # optional: protects zone edits and tests
    zones_file: str = field(default_factory=lambda: os.getenv("ZONES_FILE", ""))
    ingest_token: str = field(default_factory=lambda: os.getenv("INGEST_TOKEN", ""))
    sim_vehicles: int = field(default_factory=lambda: int(os.getenv("SIM_VEHICLES", 12)))
    sim_interval_s: float = field(default_factory=lambda: _f("SIM_INTERVAL_S", 1.0))
    sim_seed: int = field(default_factory=lambda: int(os.getenv("SIM_SEED", 7)))
    active_within_s: float = field(default_factory=lambda: _f("ACTIVE_WITHIN_S", 30))
    kafka: Dict[str, str] = field(default_factory=lambda: {
        "bootstrap": os.getenv("KAFKA_BOOTSTRAP", ""),
        "topic": os.getenv("KAFKA_TOPIC", ""),
        # Condense only lets a user read with groups that start with "<username>_", so default to that prefix
        "group": os.getenv("KAFKA_GROUP") or ((os.getenv("KAFKA_USERNAME", "") + "_") if os.getenv("KAFKA_USERNAME") else "") + "fleet-guardian",
        "protocol": os.getenv("KAFKA_SECURITY_PROTOCOL", "SASL_SSL"),
        "mechanism": os.getenv("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512"),
        "username": os.getenv("KAFKA_USERNAME", ""),
        "password": os.getenv("KAFKA_PASSWORD", ""),
        "ca_file": os.getenv("KAFKA_CA_FILE", ""),
        "client_cert": os.getenv("KAFKA_CLIENT_CERT", ""),
        "client_key": os.getenv("KAFKA_CLIENT_KEY", ""),
        "offset_reset": os.getenv("KAFKA_OFFSET_RESET", "latest"),
    })
    risk: RiskConfig = field(default_factory=RiskConfig)
    forecast: ForecastConfig = field(default_factory=lambda: ForecastConfig(forecast_refresh_s=_f("FORECAST_REFRESH_S", 2.0)))
    telemetry_store_every_s: float = field(default_factory=lambda: _f("TELEMETRY_STORE_EVERY_S", 2.0))
    alerts_topic: str = field(default_factory=lambda: os.getenv("ALERTS_TOPIC", ""))
    alerts_min_severity: str = field(default_factory=lambda: os.getenv("ALERTS_MIN_SEVERITY", "critical"))
    drivers_file: str = field(default_factory=lambda: os.getenv("DRIVERS_FILE", ""))
    stations_file: str = field(default_factory=lambda: os.getenv("STATIONS_FILE", ""))
    roads_file: str = field(default_factory=lambda: os.getenv("ROADS_FILE", ""))   # "" = bundled OSM roads, "none" = off
    sim_scale: float = field(default_factory=lambda: _f("SIM_TIME_SCALE", 3.0))   # simulated vehicles move this much faster than real time
