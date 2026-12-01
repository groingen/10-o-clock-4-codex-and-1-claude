CREATE TABLE IF NOT EXISTS catalog (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('site_type','resource','asset_type','work_type','field')),
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE(kind, code)
);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    region TEXT NOT NULL,
    city TEXT NOT NULL,
    address TEXT NOT NULL,
    area REAL NOT NULL CHECK (area > 0),
    floors INTEGER NOT NULL CHECK (floors > 0),
    hours TEXT NOT NULL,
    responsible TEXT NOT NULL,
    type_id INTEGER NOT NULL REFERENCES catalog(id),
    photo TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '',
    demo_media TEXT NOT NULL DEFAULT '',
    attributes TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS sites_region_type ON sites(region, type_id);

CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    name TEXT NOT NULL,
    position TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);
CREATE INDEX IF NOT EXISTS employees_site ON employees(site_id, active, name);

CREATE TABLE IF NOT EXISTS readings (
    site_id INTEGER NOT NULL REFERENCES sites(id),
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    month TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value >= 0),
    previous_final INTEGER CHECK (previous_final >= 0),
    PRIMARY KEY(site_id, resource_id, month)
);
CREATE INDEX IF NOT EXISTS readings_month ON readings(month);

CREATE TABLE IF NOT EXISTS opening_readings (
    site_id INTEGER NOT NULL REFERENCES sites(id),
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    month TEXT NOT NULL,
    recorded_on TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value >= 0),
    PRIMARY KEY(site_id, resource_id)
);

CREATE TABLE IF NOT EXISTS attendance (
    site_id INTEGER NOT NULL REFERENCES sites(id),
    month TEXT NOT NULL,
    visitors INTEGER NOT NULL CHECK (visitors >= 0),
    PRIMARY KEY(site_id, month)
);

CREATE TABLE IF NOT EXISTS monthly_conditions (
    site_id INTEGER NOT NULL REFERENCES sites(id),
    month TEXT NOT NULL,
    working_days INTEGER CHECK (working_days BETWEEN 0 AND 31),
    heating_degree_days INTEGER CHECK (heating_degree_days >= 0),
    PRIMARY KEY(site_id, month)
);

CREATE TABLE IF NOT EXISTS tariffs (
    region TEXT NOT NULL,
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    start_month TEXT NOT NULL,
    rate INTEGER NOT NULL CHECK (rate >= 0),
    PRIMARY KEY(region, resource_id, start_month)
);

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    type_id INTEGER NOT NULL REFERENCES catalog(id),
    name TEXT NOT NULL,
    serial TEXT NOT NULL DEFAULT '',
    UNIQUE(site_id, name)
);

CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    type_id INTEGER NOT NULL REFERENCES catalog(id),
    asset_id INTEGER REFERENCES assets(id),
    title TEXT NOT NULL,
    contractor TEXT NOT NULL DEFAULT '',
    due TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('planned','progress','done')),
    description TEXT NOT NULL DEFAULT '',
    finished TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS works_due ON works(due, site_id);

CREATE TABLE IF NOT EXISTS alert_reviews (
    work_id INTEGER PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    month TEXT NOT NULL,
    confirmed_cause TEXT NOT NULL DEFAULT '',
    action_taken TEXT NOT NULL DEFAULT '',
    UNIQUE(site_id, resource_id, month)
);
CREATE INDEX IF NOT EXISTS alert_reviews_month ON alert_reviews(month);

CREATE TABLE IF NOT EXISTS advice_ratings (
    month TEXT NOT NULL,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    advice_code TEXT NOT NULL,
    rater_id TEXT NOT NULL,
    stars INTEGER NOT NULL CHECK (typeof(stars) = 'integer' AND stars BETWEEN 0 AND 5),
    feedback_month TEXT,
    PRIMARY KEY(month, site_id, resource_id, advice_code, rater_id)
);

CREATE TABLE IF NOT EXISTS advice_applications (
    work_id INTEGER PRIMARY KEY REFERENCES alert_reviews(work_id) ON DELETE CASCADE,
    advice_code TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    context TEXT NOT NULL,
    applied INTEGER CHECK (applied IN (0, 1))
);

CREATE TABLE IF NOT EXISTS advice_skips (
    month TEXT NOT NULL,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    resource_id INTEGER NOT NULL REFERENCES catalog(id),
    advice_code TEXT NOT NULL,
    rater_id TEXT NOT NULL,
    context TEXT NOT NULL,
    PRIMARY KEY(month, site_id, resource_id, advice_code, rater_id)
);

CREATE TABLE IF NOT EXISTS daily_weather (
    region TEXT NOT NULL,
    city TEXT NOT NULL,
    day TEXT NOT NULL,
    heating_degree_days INTEGER NOT NULL CHECK (heating_degree_days >= 0),
    PRIMARY KEY(region, city, day)
);
