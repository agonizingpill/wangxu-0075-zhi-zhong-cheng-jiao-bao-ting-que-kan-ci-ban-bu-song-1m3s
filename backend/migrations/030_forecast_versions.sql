-- Versioned kiosk forecasts: each edit keeps the backtest that justified it.
CREATE TABLE shortage_forecasts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kiosk text NOT NULL REFERENCES news_kiosks(code),
    edition text NOT NULL REFERENCES press_editions(code),
    arrival_block text NOT NULL CHECK(arrival_block IN ('dawn','noon')),
    version integer NOT NULL CHECK(version > 0),
    status text NOT NULL CHECK(status IN ('current','superseded')),
    estimator text NOT NULL,
    pool_level text NOT NULL,
    sample_days integer NOT NULL,
    q50 integer NOT NULL,
    q90 integer NOT NULL,
    history_sha256 text NOT NULL,
    history_digest text NOT NULL,
    backtest jsonb NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    superseded_at timestamptz,
    UNIQUE(kiosk,edition,version)
);
CREATE UNIQUE INDEX shortage_forecasts_current
    ON shortage_forecasts(kiosk,edition) WHERE status='current';
CREATE INDEX archived_shortages_recent
    ON archived_shortages(kiosk,arrival_block,service_day DESC);
