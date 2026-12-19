# Golden examples

Verified question -> SQL pairs. These are injected into the LLM context when
the related tables are selected.

### Monthly revenue

```sql
SELECT substr(o.order_date, 1, 7) AS month,
       ROUND(SUM(oi.unit_price * oi.quantity), 2) AS revenue
FROM orders o
JOIN order_items oi ON oi.order_id = o.id
WHERE o.status IN ('shipped', 'delivered')
GROUP BY substr(o.order_date, 1, 7)
ORDER BY month DESC
```

### Top products by units sold

```sql
SELECT p.name, SUM(oi.quantity) AS units
FROM order_items oi
JOIN products p ON p.id = oi.product_id
GROUP BY p.name
ORDER BY units DESC
```

### Customers who never placed an order

```sql
SELECT c.full_name, c.country
FROM customers c
LEFT JOIN orders o ON o.customer_id = c.id
WHERE o.id IS NULL
```
