-- SPDX-License-Identifier: MIT
-- What the upgrade must keep of seed.sql's rows: CI's Deployment job runs it after the
-- upgrade, and psql fails on the first exception (ON_ERROR_STOP).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM accounts.accounts
        WHERE id = '0193f0a0-0000-7000-8000-000000000001'
            AND display_name = 'An owner' AND email = 'owner@example.com'
            AND languages = ARRAY['vi', 'en'] AND version = 1
    ) THEN
        RAISE EXCEPTION 'the account was not kept';
    END IF;
    IF NOT EXISTS (
        SELECT FROM accounts.homes
        WHERE id = '0193f0a0-0000-7000-8000-000000000002'
            AND name = 'A home' AND time_zone = 'Asia/Ho_Chi_Minh'
            AND languages = ARRAY['vi'] AND version = 1
    ) THEN
        RAISE EXCEPTION 'the home was not kept';
    END IF;
    IF NOT EXISTS (
        SELECT FROM accounts.members
        WHERE id = '0193f0a0-0000-7000-8000-000000000003'
            AND home_id = '0193f0a0-0000-7000-8000-000000000002'
            AND account_id = '0193f0a0-0000-7000-8000-000000000001'
            AND role = 'owner' AND version = 1
    ) THEN
        RAISE EXCEPTION 'the owner was not kept';
    END IF;
    IF NOT EXISTS (
        SELECT FROM devices.devices
        WHERE id = '0193f0a0-0000-7000-8000-000000000004'
            AND home_id = '0193f0a0-0000-7000-8000-000000000002'
            AND software = '1.0.0' AND link_major = 3 AND link_minor = 13
            AND name = 'A robot' AND version = 1
            -- Bound before the cloud kept a registration's jti: never held (devices_0012).
            AND registration_hash IS NULL AND NOT registration_named AND NOT held
            AND held_registration_hash IS NULL
    ) THEN
        RAISE EXCEPTION 'the device was not kept';
    END IF;
END
$$;
