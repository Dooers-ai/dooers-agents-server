# Cards in web chat

Yield one durable `carousel` event with 1–20 cards in display order. The SDK validates
the payload before delivery. Deploy the web renderer before enabling the new tool.

```python
yield send.carousel(
    message="Opções encontradas",
    items=[
        send.card(
            product["title"], variant="product", id=str(product["sku"]),
            price=product["price"], currency=product["currency"],
            url=product["url"], image_url=product.get("image_url"),
            actions=[{"label": "Ver oferta", "url": product["url"]}],
        )
        for product in results[:20]
    ],
)
```

Only title is required per card. A priced send.card defaults to product and other
cards default to generic. Specify variant when sending raw dictionaries.
Products support seller, logo_url, price, original_price, currency (BRL by default),
installments (display text), rating (0–5) and review_count. Use source for article,
role for profile, address for place, and image_url and image_alt for image.
All variants accept description, up to four badges and three link actions.

Use real, public HTTPS URLs. Browsers fetch media directly. Do not embed private credentials
or assume expiring URLs will be refreshed on replay. Links open in a new tab and do not
execute agent actions. Clients without the renderer need a separate text response.
