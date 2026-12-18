-- 04_food_diary.sql — body weight and the food diary. Applied by
-- backend/src/bootstrap.py at app startup, after 03_secure_users.sql
-- (SCHEMA_VERSION 2). Idempotent and additive only (I7), same rules as
-- 02_schema.sql.
--
-- The shape, in one paragraph: `foods` is the eater's own food database, with
-- nutrition for ONE serving and a usual amount. `food_units` says how many
-- servings one box, gram or cup of that food is, so an amount can be logged the
-- way it was eaten ("half a box"). `food_components` names the parts of a food
-- that can be left off ("ketchup", "bun"). `food_entries` is the diary: one row
-- per thing eaten, holding the amount as said, the share of it actually eaten,
-- and a snapshot of the resulting numbers, so editing a food later never
-- rewrites history. `food_entry_mods` records what was removed from or added to
-- that one entry.
--
-- Nutrition columns are NULL when the value is unknown. Unknown is not zero.

-- ---------------------------------------------------------------------------
-- Body weight
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS load_log.body_weights (
    id                SERIAL PRIMARY KEY,
    measured_on       DATE NOT NULL UNIQUE,
    weight_lbs        NUMERIC(5, 1) NOT NULL CHECK (weight_lbs > 0),
    -- Where the row came from: 'manual', 'agent', or the name of an import.
    source            TEXT NOT NULL DEFAULT 'manual',
    -- The source's own last-changed time, when it had one.
    source_updated_at TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Foods
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS load_log.foods (
    id             SERIAL PRIMARY KEY,
    name           TEXT NOT NULL,
    -- The maker or the restaurant.
    brand          TEXT,
    -- What one serving is, in words: "1 cup prepared", "1 burger", "150 g".
    serving_label  TEXT NOT NULL DEFAULT 'serving',
    -- Nutrition for one serving.
    calories       NUMERIC NOT NULL,
    fat_g          NUMERIC,
    protein_g      NUMERIC,
    carbs_g        NUMERIC,
    sat_fat_g      NUMERIC,
    sugars_g       NUMERIC,
    fiber_g        NUMERIC,
    cholesterol_mg NUMERIC,
    sodium_mg      NUMERIC,
    -- The amount suggested when this food is logged again. Set on purpose,
    -- never as a side effect of logging: eating 3/4 of a box once does not
    -- change a usual of half a box.
    usual_quantity NUMERIC,
    usual_unit     TEXT,
    -- Where the numbers came from ('manual', 'agent', an import, a public food
    -- database) and that source's own id for the food.
    source         TEXT NOT NULL DEFAULT 'manual',
    source_ref     TEXT,
    note           TEXT,
    -- A food is never deleted, because diary entries point at it.
    archived       BOOLEAN NOT NULL DEFAULT false,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, source_ref)
);

CREATE TABLE IF NOT EXISTS load_log.food_units (
    id                SERIAL PRIMARY KEY,
    food_id           INTEGER NOT NULL REFERENCES load_log.foods (id) ON DELETE CASCADE,
    -- 'box', 'g', 'cup', 'each', 'slice'. The unit 'serving' is implied (1) and
    -- has no row.
    unit              TEXT NOT NULL,
    -- How many servings one of this unit is: a 3.5-serving box is 3.5.
    servings_per_unit NUMERIC NOT NULL CHECK (servings_per_unit > 0),
    UNIQUE (food_id, unit)
);

CREATE TABLE IF NOT EXISTS load_log.food_components (
    id             SERIAL PRIMARY KEY,
    food_id        INTEGER NOT NULL REFERENCES load_log.foods (id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    -- What this part contributes to one serving of the food.
    calories       NUMERIC NOT NULL,
    fat_g          NUMERIC,
    protein_g      NUMERIC,
    carbs_g        NUMERIC,
    sat_fat_g      NUMERIC,
    sugars_g       NUMERIC,
    fiber_g        NUMERIC,
    cholesterol_mg NUMERIC,
    sodium_mg      NUMERIC,
    UNIQUE (food_id, name)
);

-- ---------------------------------------------------------------------------
-- Diary
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS load_log.food_entries (
    id             SERIAL PRIMARY KEY,
    eaten_on       DATE NOT NULL,
    meal           TEXT NOT NULL CHECK (meal IN ('breakfast', 'lunch', 'dinner', 'snacks')),
    food_id        INTEGER NOT NULL REFERENCES load_log.foods (id),
    -- The food's name when it was logged.
    name           TEXT NOT NULL,
    -- The amount as said: 0.5 'box'. `servings` is that amount in the food's
    -- servings, NULL when the unit could not be resolved (some imported rows).
    quantity       NUMERIC NOT NULL CHECK (quantity > 0),
    unit           TEXT NOT NULL,
    servings       NUMERIC,
    -- The share of that amount actually eaten, and whose plate it came from:
    -- half of someone else's mac and cheese is their amount with portion 0.5.
    portion        NUMERIC NOT NULL DEFAULT 1 CHECK (portion > 0),
    portion_of     TEXT,
    -- Where it was eaten or ordered from, when that is a restaurant.
    place          TEXT,
    -- What was eaten, after modifications and portion.
    calories       NUMERIC NOT NULL,
    fat_g          NUMERIC,
    protein_g      NUMERIC,
    carbs_g        NUMERIC,
    sat_fat_g      NUMERIC,
    sugars_g       NUMERIC,
    fiber_g        NUMERIC,
    cholesterol_mg NUMERIC,
    sodium_mg      NUMERIC,
    note           TEXT,
    -- Entries are hidden, never removed.
    deleted        BOOLEAN NOT NULL DEFAULT false,
    source         TEXT NOT NULL DEFAULT 'manual',
    source_ref     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, source_ref)
);

CREATE INDEX IF NOT EXISTS food_entries_eaten_on_idx
    ON load_log.food_entries (eaten_on);

CREATE INDEX IF NOT EXISTS food_entries_food_id_idx
    ON load_log.food_entries (food_id);

CREATE TABLE IF NOT EXISTS load_log.food_entry_mods (
    id             SERIAL PRIMARY KEY,
    entry_id       INTEGER NOT NULL REFERENCES load_log.food_entries (id) ON DELETE CASCADE,
    action         TEXT NOT NULL CHECK (action IN ('remove', 'add', 'swap')),
    name           TEXT NOT NULL,
    -- The signed change to the entry's whole amount, before its portion is
    -- applied: removing ketchup from two burgers is twice ketchup, negative.
    calories       NUMERIC NOT NULL,
    fat_g          NUMERIC,
    protein_g      NUMERIC,
    carbs_g        NUMERIC,
    sat_fat_g      NUMERIC,
    sugars_g       NUMERIC,
    fiber_g        NUMERIC,
    cholesterol_mg NUMERIC,
    sodium_mg      NUMERIC
);

CREATE INDEX IF NOT EXISTS food_entry_mods_entry_id_idx
    ON load_log.food_entry_mods (entry_id);

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON
    load_log.body_weights,
    load_log.foods,
    load_log.food_units,
    load_log.food_components,
    load_log.food_entries,
    load_log.food_entry_mods
  TO load_log_user;

GRANT USAGE, SELECT ON
    load_log.body_weights_id_seq,
    load_log.foods_id_seq,
    load_log.food_units_id_seq,
    load_log.food_components_id_seq,
    load_log.food_entries_id_seq,
    load_log.food_entry_mods_id_seq
  TO load_log_user;
