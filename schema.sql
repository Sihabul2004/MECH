-- MECH v3 schema (Neon PostgreSQL). Safe to re-run.
-- Uses only built-ins; gen_random_uuid() is available on Neon by default.

CREATE TABLE IF NOT EXISTS users (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  role          text NOT NULL CHECK (role IN ('customer','workshop','admin')),
  name          text NOT NULL,
  email         text NOT NULL UNIQUE,
  phone         text,
  password_hash text NOT NULL,
  email_verified boolean NOT NULL DEFAULT false,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS email_otps (
  id         bigserial PRIMARY KEY,
  user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  code_hash  text NOT NULL,
  attempts   int  NOT NULL DEFAULT 0,
  expires_at timestamptz NOT NULL,
  used       boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS services (
  id         serial PRIMARY KEY,
  name       text NOT NULL UNIQUE,
  category   text NOT NULL,
  vehicle    text NOT NULL DEFAULT 'both' CHECK (vehicle IN ('car','bike','both')),
  sos_ok     boolean NOT NULL DEFAULT false,   -- offered as emergency/roadside
  base_price numeric(10,2),                    -- BDT, indicative only
  active     boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS workshops (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name        text NOT NULL,
  area        text NOT NULL,
  address     text NOT NULL,
  lat         double precision,
  lng         double precision,
  modes       text[] NOT NULL DEFAULT '{in_workshop}',  -- sos | in_home | in_workshop
  service_ids int[]  NOT NULL DEFAULT '{}',
  status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','suspended')),
  rating      numeric(3,2) NOT NULL DEFAULT 0,
  rating_count int NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS workshops_area_idx ON workshops (area) WHERE status = 'approved';

CREATE TABLE IF NOT EXISTS bookings (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code         text NOT NULL UNIQUE,                 -- shown to guests, e.g. MB-7K2QX9
  customer_id  uuid REFERENCES users(id) ON DELETE SET NULL,   -- NULL = guest booking
  guest_name   text NOT NULL,
  guest_phone  text NOT NULL,
  vehicle_type text NOT NULL CHECK (vehicle_type IN ('car','bike')),
  vehicle_model text,
  mode         text NOT NULL CHECK (mode IN ('sos','in_home','in_workshop')),
  service_id   int REFERENCES services(id),
  description  text,
  address      text,
  lat          double precision,
  lng          double precision,
  workshop_id  uuid REFERENCES workshops(id),        -- NULL = open request
  status       text NOT NULL DEFAULT 'requested'
               CHECK (status IN ('requested','quoted','accepted','in_progress','completed','cancelled')),
  quoted_price numeric(10,2),
  eta_minutes  int,
  workshop_note text,
  scheduled_at timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS bookings_workshop_idx ON bookings (workshop_id, status);
CREATE INDEX IF NOT EXISTS bookings_open_idx ON bookings (status) WHERE workshop_id IS NULL;
CREATE INDEX IF NOT EXISTS bookings_customer_idx ON bookings (customer_id);

CREATE TABLE IF NOT EXISTS booking_events (
  id         bigserial PRIMARY KEY,
  booking_id uuid NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
  status     text NOT NULL,
  note       text,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- One source of truth for the 3 portals: customer pays/claims, workshop or admin confirms.
CREATE TABLE IF NOT EXISTS payments (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  booking_id   uuid NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
  method       text NOT NULL CHECK (method IN ('bkash','nagad','cash')),
  trx_id       text,
  amount       numeric(10,2) NOT NULL,
  platform_fee numeric(10,2) NOT NULL DEFAULT 0,
  status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed','rejected')),
  confirmed_by uuid REFERENCES users(id),
  created_at   timestamptz NOT NULL DEFAULT now(),
  confirmed_at timestamptz
);
CREATE INDEX IF NOT EXISTS payments_booking_idx ON payments (booking_id);

CREATE TABLE IF NOT EXISTS reviews (
  id          bigserial PRIMARY KEY,
  booking_id  uuid NOT NULL UNIQUE REFERENCES bookings(id) ON DELETE CASCADE,
  workshop_id uuid NOT NULL REFERENCES workshops(id) ON DELETE CASCADE,
  rating      int NOT NULL CHECK (rating BETWEEN 1 AND 5),
  comment     text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO services (name, category, vehicle, sos_ok, base_price) VALUES
  ('Battery jump-start / replacement', 'Electrical', 'both', true, 500),
  ('Flat tyre / puncture repair',      'Tyres',      'both', true, 300),
  ('Towing',                           'Recovery',   'both', true, 2500),
  ('Out of fuel delivery',             'Roadside',   'both', true, 400),
  ('Engine oil change',                'Servicing',  'both', false, 1800),
  ('General service / tune-up',        'Servicing',  'both', false, 3500),
  ('Brake pads / brake service',       'Brakes',     'both', false, 2200),
  ('AC service & gas refill',          'AC',         'car',  false, 3000),
  ('Chain & sprocket service',         'Drivetrain', 'bike', false, 900),
  ('Denting & painting',               'Body',       'both', false, 6000),
  ('Diagnostics (engine light / scan)','Diagnostics','both', false, 1000)
ON CONFLICT (name) DO NOTHING;

-- ---- v3.1 additions (all idempotent) ----
ALTER TABLE email_otps ADD COLUMN IF NOT EXISTS purpose text NOT NULL DEFAULT 'verify';   -- verify | reset
ALTER TABLE workshops  ADD COLUMN IF NOT EXISTS available boolean NOT NULL DEFAULT true;  -- accepting new jobs
ALTER TABLE bookings   ADD COLUMN IF NOT EXISTS guest_email text;                         -- optional, for updates
ALTER TABLE payments   ADD COLUMN IF NOT EXISTS fee_settled_at timestamptz;               -- platform fee paid by workshop
ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_status_check;
ALTER TABLE payments ADD CONSTRAINT payments_status_check CHECK (status IN ('pending','confirmed','rejected','refunded'));

-- Several workshops can quote one request; the customer picks one.
CREATE TABLE IF NOT EXISTS quotes (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  booking_id  uuid NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
  workshop_id uuid NOT NULL REFERENCES workshops(id) ON DELETE CASCADE,
  price       numeric(10,2) NOT NULL,
  eta_minutes int,
  note        text,
  status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active','chosen','declined')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (booking_id, workshop_id)
);
CREATE INDEX IF NOT EXISTS quotes_booking_idx ON quotes (booking_id, status);
