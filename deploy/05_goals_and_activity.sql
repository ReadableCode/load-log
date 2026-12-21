-- 05_goals_and_activity.sql: the daily calorie goal and the activity that adds
-- to it. Applied by backend/src/bootstrap.py at app startup, after
-- 04_food_diary.sql (SCHEMA_VERSION 3). Idempotent and additive only (I7).
--
-- The day's budget is the goal plus what activity burned:
--
--     budget = goal in force that day + sum of that day's activity calories
--
-- so the goal is set for a day with no exercise, and a workout earns its
-- calories on the day it is done.

-- ---------------------------------------------------------------------------
-- Calorie goal
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS load_log.calorie_goals (
    id             SERIAL PRIMARY KEY,
    -- The goal holds from this day until a later row takes over. Past days keep
    -- the goal they had.
    effective_from DATE NOT NULL UNIQUE,
    -- Calories for a day with no activity logged.
    calories       NUMERIC NOT NULL CHECK (calories > 0),
    protein_g      NUMERIC,
    -- How the number was arrived at.
    note           TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Activity
-- ---------------------------------------------------------------------------
-- One row per session: 45 minutes of weight training. Separate from
-- workout_sets, which records the sets lifted, not the time or the calories.

CREATE TABLE IF NOT EXISTS load_log.activity_sessions (
    id         SERIAL PRIMARY KEY,
    done_on    DATE NOT NULL,
    activity   TEXT NOT NULL,
    minutes    NUMERIC NOT NULL CHECK (minutes > 0),
    -- Calories burned, added to that day's budget.
    calories   NUMERIC NOT NULL CHECK (calories >= 0),
    note       TEXT,
    -- Sessions are hidden, never removed.
    deleted    BOOLEAN NOT NULL DEFAULT false,
    source     TEXT NOT NULL DEFAULT 'manual',
    source_ref TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, source_ref)
);

CREATE INDEX IF NOT EXISTS activity_sessions_done_on_idx
    ON load_log.activity_sessions (done_on);

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON
    load_log.calorie_goals,
    load_log.activity_sessions
  TO load_log_user;

GRANT USAGE, SELECT ON
    load_log.calorie_goals_id_seq,
    load_log.activity_sessions_id_seq
  TO load_log_user;
