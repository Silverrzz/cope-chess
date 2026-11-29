ALTER TABLE game_clock_calibrations
    ALTER COLUMN white_reference_nps DROP NOT NULL,
    ALTER COLUMN white_worker_nps DROP NOT NULL,
    ALTER COLUMN black_reference_nps DROP NOT NULL,
    ALTER COLUMN black_worker_nps DROP NOT NULL;

ALTER TABLE game_clock_calibrations
    ADD CONSTRAINT game_clock_calibrations_white_measurements_paired
        CHECK ((white_reference_nps IS NULL) = (white_worker_nps IS NULL)),
    ADD CONSTRAINT game_clock_calibrations_black_measurements_paired
        CHECK ((black_reference_nps IS NULL) = (black_worker_nps IS NULL));
