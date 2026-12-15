-- ZCL1: Owner-set display name per client (overrides registered name in UI; NULL uses registered name).

ALTER TABLE clients
    ADD COLUMN IF NOT EXISTS display_name TEXT;
