use hippo_core::storage::open_db;

#[test]
fn knowledge_node_edits_stay_in_sync_with_full_text_search() {
    let dir = tempfile::tempdir().unwrap();
    let conn = open_db(&dir.path().join("hippo.db")).unwrap();
    let hits = |query: &str| {
        conn.query_row(
            "SELECT count(*) FROM knowledge_fts WHERE knowledge_fts MATCH ?1",
            [query],
            |row| row.get::<_, i64>(0),
        )
        .unwrap()
    };

    conn.execute(
        r#"INSERT INTO knowledge_nodes (uuid, content, embed_text)
           VALUES ('u', '{"summary":"design"}', 'migration notes')"#,
        [],
    )
    .unwrap();
    assert_eq!(hits("summary:design AND embed_text:migration"), 1);

    conn.execute(
        r#"UPDATE knowledge_nodes SET content = '{"summary":"revised"}', embed_text = 'new body'
           WHERE uuid = 'u'"#,
        [],
    )
    .unwrap();
    assert_eq!(hits("design OR migration"), 0);
    assert_eq!(hits("summary:revised AND embed_text:body"), 1);

    conn.execute("DELETE FROM knowledge_nodes WHERE uuid = 'u'", [])
        .unwrap();
    let rows: i64 = conn
        .query_row("SELECT count(*) FROM knowledge_fts", [], |row| row.get(0))
        .unwrap();
    assert_eq!(rows, 0);
}
