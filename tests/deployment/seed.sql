-- SPDX-License-Identifier: MIT
-- Rows that the previous version of the cloud keeps, which an upgrade must keep too. CI's
-- Deployment job writes them once the previous version's migrate has run, and check.sql
-- reads them after the upgrade (deploy/README.md, Upgrading).
--
-- The job seeds from the previous version's copy of this file, written for its tables. A
-- migration that changes these tables changes check.sql, to what the upgrade must keep, and
-- this file, to its new tables, from which the next upgrade seeds.
BEGIN;

INSERT INTO accounts.accounts (id, display_name, email, languages, version, create_time)
VALUES (
    '0193f0a0-0000-7000-8000-000000000001', 'An owner', 'owner@example.com',
    ARRAY['vi', 'en'], 1, '2026-12-23T00:00:00Z'
);

INSERT INTO accounts.homes (id, name, time_zone, languages, version, create_time)
VALUES (
    '0193f0a0-0000-7000-8000-000000000002', 'A home', 'Asia/Ho_Chi_Minh', ARRAY['vi'], 1,
    '2026-12-23T00:00:00Z'
);

INSERT INTO accounts.members (id, home_id, account_id, display_name, role, version, create_time)
VALUES (
    '0193f0a0-0000-7000-8000-000000000003', '0193f0a0-0000-7000-8000-000000000002',
    '0193f0a0-0000-7000-8000-000000000001', 'An owner', 'owner', 1, '2026-12-23T00:00:00Z'
);

INSERT INTO devices.devices (
    id, home_id, create_time, kind, model, software, link_major, link_minor, name, version
)
VALUES (
    '0193f0a0-0000-7000-8000-000000000004', '0193f0a0-0000-7000-8000-000000000002',
    '2026-12-23T00:00:00Z', 'robot', 'v1', '1.0.0', 3, 13, 'A robot', 1
);

COMMIT;
