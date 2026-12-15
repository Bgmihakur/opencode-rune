def all_products(products):
    return list(products)


def list_products(products, page=1, page_size=10):
    # BUG: ignores pagination and validation.
    items = list(products)
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": len(items),
        "total_pages": 1,
        "has_next": False,
    }
