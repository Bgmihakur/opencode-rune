def import_rows(rows):
    # BUG: crashes on missing keys and silently accepts non-positive quantities.
    imported = []
    for row in rows:
        qty = int(row["qty"])
        imported.append({"sku": row["sku"], "qty": qty})
    return imported
