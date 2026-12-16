"""Maintain the quota totals in the same transaction as the underlying records."""


def install_total(db, table, columns, byte_expression):
    # All identifiers and expressions are supplied by the schema, never by requests.
    db.execute("""CREATE TABLE IF NOT EXISTS storage_totals(
        source TEXT PRIMARY KEY, bytes INTEGER NOT NULL, records INTEGER NOT NULL)""")
    if db.execute("SELECT 1 FROM storage_totals WHERE source=?", (table,)).fetchone():
        return
    value = byte_expression.format(row=table)
    db.execute(f"INSERT INTO storage_totals SELECT ?, COALESCE(SUM({value}),0), COUNT(*) FROM {table}", (table,))
    new = byte_expression.format(row="new")
    old = byte_expression.format(row="old")
    for event, operation, change, count in [
        ("insert", "INSERT", new, 1),
        ("delete", "DELETE", f"-({old})", -1),
        ("update", "UPDATE OF " + columns, f"({new}) - ({old})", 0),
    ]:
        db.execute(f"""CREATE TRIGGER usage_{table}_{event} AFTER {operation} ON {table} BEGIN
            UPDATE storage_totals SET bytes=bytes+({change}), records=records+({count}) WHERE source='{table}';
        END""")
