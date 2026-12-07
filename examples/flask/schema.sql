CREATE TABLE IF NOT EXISTS public.shop_order (
  id bigserial PRIMARY KEY,
  customer text NOT NULL,
  status text NOT NULL,
  total numeric(10, 2) NOT NULL
);
-- The application role of the README (step 1 creates it) reads and writes the orders, and
-- nothing else: it is not the role that installs capture.
GRANT SELECT, INSERT, UPDATE ON public.shop_order TO app_user;
GRANT USAGE ON SEQUENCE public.shop_order_id_seq TO app_user;
