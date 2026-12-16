"""Literal substring search, indexed by SQLite and ordered by the feed cursor."""
import itertools

ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# Match LIKE's ASCII folding and termination at NUL. Padding indexes short suffixes.
SOURCE = """SELECT e.seq,
    substr(lower(coalesce(e.content,'')), 1) || '  ' ||
    substr(lower(coalesce(f.original_name,'')), 1) || '  '
    FROM shared_entries e LEFT JOIN shared_items f ON f.id=e.file_id"""


def install(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='shared_search'").fetchone():
        return
    db.execute("""CREATE VIRTUAL TABLE shared_search USING fts5(
        value, tokenize='trigram case_sensitive 1', detail=none, columnsize=0)""")
    db.execute("CREATE VIRTUAL TABLE shared_search_terms USING fts5vocab(shared_search, 'row')")
    db.execute("INSERT INTO shared_search(rowid,value) " + SOURCE)
    for event in ("INSERT", "UPDATE OF seq,content,file_id"):
        remove_old = "DELETE FROM shared_search WHERE rowid=old.seq;" if event.startswith("UPDATE") else ""
        db.execute(f"""CREATE TRIGGER search_entries_{event.split()[0]} AFTER {event} ON shared_entries BEGIN
            {remove_old}
            INSERT INTO shared_search(rowid,value) {SOURCE} WHERE e.seq=new.seq;
        END""")
    db.execute("""CREATE TRIGGER search_entries_delete AFTER DELETE ON shared_entries BEGIN
        DELETE FROM shared_search WHERE rowid=old.seq;
    END""")
    db.execute(f"""CREATE TRIGGER search_file_rename AFTER UPDATE OF original_name ON shared_items BEGIN
        INSERT OR REPLACE INTO shared_search(rowid,value) {SOURCE} WHERE e.file_id=new.id;
    END""")


def quoted(term):
    return '"' + term.replace('"', '""') + '"'


def candidates(db, query):
    """Return a MATCH expression, None for a scan, or '' for a known miss."""
    if not query or '\0' in query:
        return None
    # SQLite LIKE and lower() fold ASCII only. Keep accents and other scripts literal.
    folded = query.translate(ASCII_LOWER)
    if len(folded) >= 3:
        last = len(folded) - 3
        starts = (0, last // 2, last) if last <= 3 else (*range(0, last, 3), last)
        terms = dict.fromkeys(folded[i:i+3] for i in starts)
        if last > 3 and len(terms) > 1:
            # Cover the entire literal, including an identifier inside a common
            # template. A short posting list bounds the final LIKE checks. Asking
            # for the ninth row avoids counting every hit for a frequent trigram.
            for term in terms:
                match = quoted(term)
                if db.execute("SELECT 1 FROM shared_search(?) LIMIT 1 OFFSET 8", (match,)).fetchone() is None:
                    return match
        return " AND ".join(map(quoted, terms))
    # Resolve short queries through the trigram vocabulary. For frequent prefixes
    # a reverse history scan can return a page sooner than combining many postings.
    rows = db.execute("SELECT term FROM shared_search_terms WHERE term>=? ORDER BY term LIMIT 33", (folded,))
    terms = list(itertools.takewhile(lambda term: term.startswith(folded), (row[0] for row in rows)))
    if len(terms) > 32:
        return None
    return " OR ".join(map(quoted, terms))
