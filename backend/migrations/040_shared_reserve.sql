-- Shared backup wash machines that two tour stops may reserve together on a common wash day.
CREATE TABLE backup_machines (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    machine_code text NOT NULL UNIQUE,
    sleeve_batch_size integer NOT NULL CHECK (sleeve_batch_size BETWEEN 1 AND 50),
    minutes_per_batch integer NOT NULL CHECK (minutes_per_batch BETWEEN 5 AND 240),
    shift_minutes integer NOT NULL CHECK (shift_minutes BETWEEN minutes_per_batch AND 720)
);

-- A shared-reserve agreement between exactly two stops for one target wash day.
-- Stop ids are canonicalised (stop_a_id < stop_b_id) so a pair can only agree once per day.
CREATE TABLE shared_reserve_agreements (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    backup_machine_id bigint NOT NULL REFERENCES backup_machines(id),
    target_on date NOT NULL,
    stop_a_id bigint NOT NULL REFERENCES tour_stops(id),
    stop_b_id bigint NOT NULL REFERENCES tour_stops(id),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','signed')),
    reserve_sleeves integer NOT NULL CHECK (reserve_sleeves >= 0),
    reserved_minutes integer NOT NULL CHECK (reserved_minutes >= 0),
    backtest jsonb NOT NULL CHECK (jsonb_typeof(backtest) = 'object'),
    created_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    signed_at timestamptz,
    CHECK (stop_a_id < stop_b_id),
    UNIQUE (stop_a_id, stop_b_id, target_on)
);

-- One row per stop on an agreement; the unique constraint enforces a single
-- shared reserve per stop per wash day, whether the agreement is pending or signed.
CREATE TABLE shared_reserve_parties (
    agreement_id bigint NOT NULL REFERENCES shared_reserve_agreements(id) ON DELETE CASCADE,
    stop_id bigint NOT NULL REFERENCES tour_stops(id),
    target_on date NOT NULL,
    signed_by bigint REFERENCES users(id),
    signed_at timestamptz,
    PRIMARY KEY (agreement_id, stop_id),
    UNIQUE (stop_id, target_on)
);

-- Running whole-basket shift occupancy of a backup machine for each wash day.
CREATE TABLE backup_machine_shift_usage (
    backup_machine_id bigint NOT NULL REFERENCES backup_machines(id),
    target_on date NOT NULL,
    used_minutes integer NOT NULL DEFAULT 0 CHECK (used_minutes >= 0),
    PRIMARY KEY (backup_machine_id, target_on)
);
