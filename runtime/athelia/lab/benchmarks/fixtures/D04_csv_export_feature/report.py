def summarize(rows):
    return {"count": len(rows), "total": sum(float(r.get("amount", 0)) for r in rows)}


def export_csv(rows, columns):
    # BUG: naive join without CSV quoting or proper header handling.
    lines = [",".join(columns)]
    for row in rows:
        lines.append(",".join(str(row.get(c, "")) for c in columns))
    return "\n".join(lines)
