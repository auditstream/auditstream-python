CREATE TABLE IF NOT EXISTS public.shop_order (
  id bigserial PRIMARY KEY,
  customer text NOT NULL,
  status text NOT NULL,
  total numeric(10, 2) NOT NULL
);
