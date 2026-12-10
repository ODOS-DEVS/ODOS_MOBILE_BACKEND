-- ODOS — anonymise a production copy after restoring it into staging.
--
-- Run this ONLY against the staging database, immediately after the restore
-- and before the staging API is started again.
--
-- What it keeps: every store, product, price, order, booking, review, voucher,
-- wallet balance and relationship. The business data you want to test against
-- is untouched.
--
-- What it destroys: every real name, email address, phone number, Ghana Card
-- number, date of birth, street address, saved card detail and push token.
-- After this runs, staging cannot contact a real person even if a scheduled
-- job fires or an email key gets restored by accident.
--
-- users.email and users.phone_number are UNIQUE, so replacements are numbered
-- rather than constant.

-- Addresses use @staging.odos.market, a domain ODOS owns with no mail server behind
-- it. The obvious choice, @staging.invalid, is rejected: the API validates email
-- addresses and refuses reserved domains, so every scrubbed account became unable to
-- log in at all — a 422 before the password was even checked.
--
-- Generate the hash below with, and keep the password somewhere you will find it:
--
--     .venv/bin/python -c "import bcrypt,getpass; p=getpass.getpass().encode(); \
--       print(bcrypt.hashpw(p, bcrypt.gensalt()).decode())"
--

\set ON_ERROR_STOP on

-- ---------------------------------------------------------------------------
-- Guard. This script is destructive and must never touch production.
-- Set the marker yourself, in the same session, before running:
--
--     SET odos.i_am_staging = 'yes';
--
-- ---------------------------------------------------------------------------
DO $guard$
BEGIN
  IF current_setting('odos.i_am_staging', true) IS DISTINCT FROM 'yes' THEN
    RAISE EXCEPTION
      'Refusing to run. If this really is staging, run:  SET odos.i_am_staging = ''yes'';';
  END IF;
END
$guard$;

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. Accounts
--
-- Numbered by creation order, so user1 is your oldest account and the
-- numbering is stable if you ever re-run this on a fresh copy.
--
-- Replace REPLACE_WITH_BCRYPT_HASH below before running — see the companion
-- instructions. Every account ends up with the same password, so you can sign
-- in as any vendor or customer on staging.
-- ---------------------------------------------------------------------------

WITH numbered AS (
  SELECT id, row_number() OVER (ORDER BY created_at, id) AS seq FROM users
)
UPDATE users u SET
  full_name       = 'Test User ' || numbered.seq,
  email           = 'user' || numbered.seq || '@staging.odos.market',
  phone_number    = CASE
                      WHEN u.phone_number IS NULL THEN NULL
                      ELSE '+2335' || lpad(numbered.seq::text, 8, '0')
                    END,
  hashed_password = 'REPLACE_WITH_BCRYPT_HASH',
  date_of_birth   = NULL,
  avatar_url      = NULL,
  expo_push_token = NULL      -- real devices. A push from staging would reach a real phone.
FROM numbered
WHERE u.id = numbered.id;

-- Verified phone records carry the number a second time.
WITH numbered AS (
  SELECT id, row_number() OVER (ORDER BY id) AS seq FROM user_verified_phones
)
UPDATE user_verified_phones v SET
  phone = '+2336' || lpad(numbered.seq::text, 8, '0')
FROM numbered
WHERE v.id = numbered.id;

-- ---------------------------------------------------------------------------
-- 2. Delivery addresses
--
-- city and region survive — delivery zones and shipping rules are worth
-- testing. Everything that identifies a household does not.
-- ---------------------------------------------------------------------------

UPDATE saved_addresses SET
  full_name             = 'Test Recipient',
  phone                 = '+233500000000',
  street                = 'Test Street',
  gps_code              = NULL,
  area                  = NULL,
  house_number          = NULL,
  landmark              = NULL,
  delivery_instructions = NULL,
  latitude              = NULL,
  longitude             = NULL,
  formatted_address     = NULL,
  place_id              = NULL;

-- ---------------------------------------------------------------------------
-- 3. Saved payment methods
--
-- No full card number or CVV is stored, so there is nothing catastrophic here —
-- but last four digits plus a name plus a phone number identifies a person.
-- ---------------------------------------------------------------------------

UPDATE saved_payment_methods SET
  label      = 'Test payment method',
  card_name  = CASE WHEN card_name  IS NULL THEN NULL ELSE 'Test Card'        END,
  card_last4 = CASE WHEN card_last4 IS NULL THEN NULL ELSE '0000'             END,
  expiry     = CASE WHEN expiry     IS NULL THEN NULL ELSE '12/30'            END,
  phone      = CASE WHEN phone      IS NULL THEN NULL ELSE '+233500000000'    END;

-- ---------------------------------------------------------------------------
-- 4. Vendor applications
--
-- Business name, category, description, store location and all the imagery
-- stay — that is the application content you need for testing review flows.
-- Ghana Card numbers are identity documents and are removed outright.
-- ---------------------------------------------------------------------------

UPDATE vendor_applications SET
  phone_number      = '+233500000001',
  whatsapp_number   = CASE WHEN whatsapp_number IS NULL THEN NULL ELSE '+233500000001' END,
  ghana_card_number = NULL;

-- ---------------------------------------------------------------------------
-- 5. Couriers and their applications
-- ---------------------------------------------------------------------------

WITH numbered AS (
  SELECT id, row_number() OVER (ORDER BY id) AS seq FROM courier_applications
)
UPDATE courier_applications c SET
  full_name         = 'Test Courier ' || numbered.seq,
  phone_number      = '+2337' || lpad(numbered.seq::text, 8, '0'),
  ghana_card_number = NULL
FROM numbered
WHERE c.id = numbered.id;

-- ---------------------------------------------------------------------------
-- 6. Service provider team members
-- ---------------------------------------------------------------------------

WITH numbered AS (
  SELECT id, row_number() OVER (ORDER BY id) AS seq FROM provider_team_members
)
UPDATE provider_team_members m SET
  full_name    = 'Test Team Member ' || numbered.seq,
  phone_number = CASE WHEN m.phone_number IS NULL THEN NULL
                      ELSE '+2338' || lpad(numbered.seq::text, 8, '0') END,
  email        = CASE WHEN m.email IS NULL THEN NULL
                      ELSE 'member' || numbered.seq || '@staging.odos.market' END
FROM numbered
WHERE m.id = numbered.id;

-- ---------------------------------------------------------------------------
-- 7. Store contact details
--
-- The street address stays: it is already public on the storefront and
-- delivery distance calculations need it. The phone and email are a real
-- person's and do not.
-- ---------------------------------------------------------------------------

WITH numbered AS (
  SELECT id, row_number() OVER (ORDER BY id) AS seq FROM stores
)
UPDATE stores s SET
  phone = CASE WHEN s.phone IS NULL THEN NULL
               ELSE '+2339' || lpad(numbered.seq::text, 8, '0') END,
  email = CASE WHEN s.email IS NULL THEN NULL
               ELSE 'store' || numbered.seq || '@staging.odos.market' END
FROM numbered
WHERE s.id = numbered.id;

-- ---------------------------------------------------------------------------
-- 8. Pending admin invitations
--
-- These carry a token that grants admin access. A copy of production should
-- not carry live invitations to real inboxes.
-- ---------------------------------------------------------------------------

DELETE FROM admin_invitation_roles;
DELETE FROM admin_invitations;

COMMIT;

-- ---------------------------------------------------------------------------
-- Check it worked. Every row below should look fake.
-- ---------------------------------------------------------------------------

SELECT 'users'            AS table_name, count(*) AS rows,
       count(*) FILTER (WHERE email NOT LIKE '%@staging.odos.market') AS real_looking
FROM users
UNION ALL
SELECT 'vendor_applications', count(*),
       count(*) FILTER (WHERE ghana_card_number IS NOT NULL)
FROM vendor_applications
UNION ALL
SELECT 'saved_addresses', count(*),
       count(*) FILTER (WHERE street <> 'Test Street')
FROM saved_addresses
UNION ALL
SELECT 'users with push tokens', count(*),
       count(*) FILTER (WHERE expo_push_token IS NOT NULL)
FROM users;

-- Which login is which vendor? Run this to find your way around.
SELECT u.email, u.full_name, s.title AS store
FROM users u
JOIN stores s ON s.vendor_user_id = u.id
ORDER BY u.email
LIMIT 50;
