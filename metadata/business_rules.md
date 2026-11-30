# Business rules

## Revenue definition

Revenue = SUM(order_items.unit_price * order_items.quantity) over orders whose
`status` is `'shipped'` or `'delivered'`. Never include `'cancelled'` or
`'pending'` orders in revenue figures.

## Canonical joins

- `orders.customer_id` -> `customers.id`
- `order_items.order_id` -> `orders.id`
- `order_items.product_id` -> `products.id`
- `products.category_id` -> `categories.id`

Amounts live only on `order_items`; the `orders` table has no totals. Always
aggregate through `order_items`.

## Date handling

`order_date` and `signup_date` are stored as ISO strings (`YYYY-MM-DD`). Filter
by period with `substr(order_date, 1, 7)` for months or `order_date BETWEEN
'2025-01-01' AND '2025-12-31'` for ranges.
