-- Everyone who can log in. Restaurants and riders have one extra row each
-- in their own table, with the same id.
CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    role          text NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
    name          text NOT NULL,
    email         text UNIQUE,   -- empty for test actors, which only get a token
    password_hash text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE restaurants (
    id  uuid PRIMARY KEY REFERENCES users (id),
    lat double precision NOT NULL,
    lng double precision NOT NULL
);

CREATE TABLE menu_items (
    restaurant_id uuid NOT NULL REFERENCES restaurants (id),
    name          text NOT NULL,
    price         numeric(12, 2) NOT NULL CHECK (price >= 0),
    PRIMARY KEY (restaurant_id, name)
);

CREATE TABLE riders (
    id            uuid PRIMARY KEY REFERENCES users (id),
    capacity      int NOT NULL CHECK (capacity > 0),
    active_orders int NOT NULL DEFAULT 0,
    -- The database itself refuses to overload a rider.
    CHECK (active_orders >= 0 AND active_orders <= capacity)
);

CREATE TABLE orders (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id     uuid NOT NULL REFERENCES users (id),
    restaurant_id   uuid NOT NULL REFERENCES restaurants (id),
    rider_id        uuid REFERENCES riders (id),
    status          text NOT NULL DEFAULT 'PLACED' CHECK (status IN
                    ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')),
    payment_status  text NOT NULL DEFAULT 'pending' CHECK (payment_status IN
                    ('pending', 'paid', 'refund_due')),
    items           jsonb NOT NULL,
    total           numeric(12, 2) NOT NULL,
    dropoff_lat     double precision NOT NULL,
    dropoff_lng     double precision NOT NULL,
    idempotency_key text NOT NULL,
    request_hash    text NOT NULL,
    placed_at       timestamptz NOT NULL DEFAULT now(),
    paid_at         timestamptz,
    accepted_at     timestamptz,
    ready_at        timestamptz,
    picked_up_at    timestamptz,
    delivered_at    timestamptz,
    cancelled_at    timestamptz,
    UNIQUE (customer_id, idempotency_key)
);

-- Makes the sweeper's search for unassigned orders fast.
CREATE INDEX orders_waiting_for_rider ON orders (ready_at)
    WHERE status = 'READY' AND rider_id IS NULL;

CREATE TABLE offers (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    order_id   uuid NOT NULL REFERENCES orders (id),
    rider_id   uuid NOT NULL REFERENCES riders (id),
    status     text NOT NULL DEFAULT 'pending' CHECK (status IN
               ('pending', 'accepted', 'expired', 'cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

-- No double assignment: at most one pending and one accepted offer per order.
CREATE UNIQUE INDEX one_pending_offer_per_order ON offers (order_id) WHERE status = 'pending';
CREATE UNIQUE INDEX one_accepted_offer_per_order ON offers (order_id) WHERE status = 'accepted';
CREATE INDEX offers_by_rider ON offers (rider_id) WHERE status = 'pending';

-- One row per webhook event. The primary key is what blocks replays.
CREATE TABLE payment_events (
    id          text PRIMARY KEY,
    type        text NOT NULL,
    order_id    uuid REFERENCES orders (id),
    amount      numeric(12, 2),
    received_at timestamptz NOT NULL DEFAULT now()
);
