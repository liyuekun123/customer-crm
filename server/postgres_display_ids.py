"""One transactional display-ID allocator for all migrated writers.

Install/seed the shared counters after the final offline import, before any
writer is enabled. The migration owner, never an application login, installs
the DDL. No MAX+1 at runtime and no independent manual/AI sequences.
"""
CONTRACT=[{"name":"entity","type":"text","pk":1,"notnull":True},{"name":"n","type":"bigint","pk":0,"notnull":True}]
PREFIXES={"email_outbox":"EML","tasks":"TSK","contacts":"CON","quotes":"QUO"}
ALL_PREFIXES={
    "acquisition_daily_runs":"ACQ",
    "agent_work_runs":"AWR",
    "commercial_projection_facts":"CPF",
    "contacts":"CON",
    "customers":"CUS",
    "discovery_market_references":"MKT",
    "discovery_runs":"DRN",
    "email_followup_generation":"FUP",
    "email_outbox":"EML",
    "email_reply_analysis":"AIR",
    "email_reply_analysis_revision":"AIRR",
    "events":"EVT",
    "imports":"IMP",
    "opportunity_samples":"SMP",
    "p1_verifications":"P1V",
    "prospect_candidates":"PRO",
    "prospect_evidence":"PEV",
    "prospect_product_matches":"PMT",
    "quotes":"QUO",
    "referral_detection":"REF",
    "sales_opportunities":"OPP",
    "tasks":"TSK",
    "whatsapp_outbox":"WAO",
    "whatsapp_reply_assist":"WRA",
    "worker_orchestrator_runs":"ORC",
}

def allocate_id(conn,table,prefix,width=4):
    """Allocate one monotonic formatted display ID from PostgreSQL counters."""
    from postgres_rehearsal_adapter import require_transaction
    require_transaction(conn)
    if conn.execute("SHOW transaction_read_only").fetchone()[0]!="off":
        raise PermissionError("Display ID allocation requires write transaction")
    n=conn.execute("SELECT allocate_display_id(%s)",(table,)).fetchone()[0]
    if not isinstance(n,int) or n<1:raise RuntimeError("Invalid display ID counter")
    return f"{prefix}-{n:0{int(width)}d}"

def next_display_id(conn,entity):
    from postgres_rehearsal_adapter import require_transaction
    require_transaction(conn)
    if entity not in PREFIXES:raise ValueError("Unknown display ID entity")
    return allocate_id(conn,entity,PREFIXES[entity],width=4)

def install(conn,schema,*,owner,grantees,prefixes=None):
    """Offline DDL only, caller owns transaction and trusted schema/role setup.

    Refuses a second installation instead of resetting a live counter.
    Existing identifiers are never changed, including nonnumeric legacy IDs.
    """
    from psycopg import sql
    from postgres_rehearsal_adapter import require_transaction
    require_transaction(conn)
    active_prefixes=dict(prefixes or PREFIXES)
    if not grantees or any(not entities or not set(entities)<=active_prefixes.keys() for entities in grantees.values()):
        raise ValueError("Explicit role/entity grants required")
    ident=sql.Identifier
    relation=ident(schema,"display_id_counters")
    conn.execute(sql.SQL("CREATE TABLE {}(entity text PRIMARY KEY,n bigint NOT NULL CHECK(n>=0))").format(relation))
    for entity,prefix in active_prefixes.items():
        conn.execute(sql.SQL("""INSERT INTO {}(entity,n)
            SELECT %s,COALESCE(MAX(substring(id FROM %s)::bigint),0)
            FROM {} WHERE id ~ %s""").format(relation,ident(schema,entity)),
            (entity,"^"+prefix+"-([0-9]+)$","^"+prefix+"-[0-9]+$"))
    conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(relation))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(ident(schema),ident(owner)))
    conn.execute(sql.SQL("GRANT SELECT,UPDATE ON {} TO {}").format(relation,ident(owner)))
    fn=ident(schema,"allocate_display_id")
    allowed=" OR ".join(
        "(session_user::text="+sql.Literal(role).as_string(conn)+" AND entity_name IN ("+
        ",".join(sql.Literal(entity).as_string(conn) for entity in sorted(entities))+"))"
        for role,entities in sorted(grantees.items()))
    body="""DECLARE v bigint; BEGIN
      IF NOT COALESCE(("""+allowed+"""),false) THEN
        RAISE EXCEPTION 'display ID entity not permitted' USING ERRCODE='42501';
      END IF;
      UPDATE display_id_counters SET n=n+1 WHERE entity=entity_name RETURNING n INTO v;
      IF NOT FOUND THEN RAISE EXCEPTION 'unknown display ID entity' USING ERRCODE='22023'; END IF;
      RETURN v;
    END"""
    conn.execute(sql.SQL("CREATE FUNCTION {}(entity_name text) RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog, {}, pg_temp AS {}").format(fn,ident(schema),sql.Literal(body)))
    conn.execute(sql.SQL("ALTER FUNCTION {}(text) OWNER TO {}").format(fn,ident(owner)))
    conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {}(text) FROM PUBLIC").format(fn))
    for role in grantees:
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {}(text) TO {}").format(fn,ident(role)))
