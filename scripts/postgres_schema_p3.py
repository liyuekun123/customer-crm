"""P3-1 explicit SQLite schema mappings, isolation-only.

No executable source DDL is passed through. CHECK/predicate expressions use
a restricted grammar token allowlist; unsupported forms fail closed.
"""
import hashlib
import re
from collections import Counter

TOKENS=re.compile(r"'(?:[^']|'')*'|[A-Za-z_][A-Za-z_0-9]*|-?\d+(?:\.\d+)?|<>|>=|<=|!=|[(),=<>]")
WORDS={"AND","OR","NOT","NULL","IS","IN","BETWEEN","LENGTH","TRIM","COALESCE"}
ASCII_UPPER="ABCDEFGHIJKLMNOPQRSTUVWXYZ"
ASCII_LOWER=ASCII_UPPER.lower()


def _split_top_level_csv(raw):
    parts=[];buf=[];depth=0;in_quote=False;i=0
    while i<len(raw):
        ch=raw[i]
        if in_quote:
            buf.append(ch)
            if ch=="'":
                if i+1<len(raw) and raw[i+1]=="'":
                    buf.append("'");i+=2;continue
                in_quote=False
        else:
            if ch=="'":in_quote=True;buf.append(ch)
            elif ch=="(":depth+=1;buf.append(ch)
            elif ch==")":depth-=1;buf.append(ch)
            elif ch=="," and depth==0:
                parts.append("".join(buf).strip());buf=[];i+=1;continue
            else:buf.append(ch)
        i+=1
    if buf:parts.append("".join(buf).strip())
    return parts


def _index_key_expressions(ddl):
    m=re.search(r"\bON\b\s+(?:\"[^\"]+\"|[A-Za-z_][A-Za-z_0-9]*)\s*\(",ddl or "",re.I)
    if not m:return []
    pos=m.end();start=pos;depth=1
    while pos<len(ddl) and depth:
        if ddl[pos]=="'":
            q=re.match(r"'(?:[^']|'')*'",ddl[pos:])
            if not q:raise ValueError("Unclosed literal in index DDL")
            pos+=len(q[0]);continue
        if ddl[pos]=="(":depth+=1
        elif ddl[pos]==")":depth-=1
        pos+=1
    if depth:raise ValueError("Unclosed index key list")
    return _split_top_level_csv(ddl[start:pos-1])


def _ensure_json_has_key_fn(c,schema):
    from psycopg import sql
    c.execute(sql.SQL("""CREATE OR REPLACE FUNCTION {}.p3_json_has_key(raw text, key_name text)
        RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
        BEGIN
            IF raw IS NULL THEN RETURN FALSE; END IF;
            RETURN jsonb_typeof(raw::jsonb) = 'object' AND (raw::jsonb ? key_name);
        EXCEPTION WHEN invalid_text_representation THEN
            RETURN FALSE;
        END $$""").format(sql.Identifier(schema)))


def _partial_predicate(c,schema,raw,columns):
    from psycopg import sql
    m_json=re.fullmatch(
        r"\s*json_valid\(\s*([A-Za-z_][A-Za-z_0-9]*)\s*\)\s+AND\s+json_type\(\s*([A-Za-z_][A-Za-z_0-9]*)\s*,\s*'\$\.([A-Za-z_][A-Za-z_0-9]*)'\s*\)\s+IS\s+NOT\s+NULL\s*",
        raw,re.I)
    if m_json and m_json[1]==m_json[2] and m_json[1] in columns:
        _ensure_json_has_key_fn(c,schema)
        return sql.SQL("{}.p3_json_has_key({}, {})").format(
            sql.Identifier(schema),sql.Identifier(m_json[1]),sql.Literal(m_json[3]))
    # Translate allowlisted instr(col, 'lit') > 0 -> pg_catalog.strpos(col, 'lit') > 0
    instr_pat=re.compile(r"\binstr\(\s*([A-Za-z_][A-Za-z_0-9]*)\s*,\s*('(?:[^']|'')*')\s*\)",re.I)
    if instr_pat.search(raw):
        parts=[];pos=0
        while pos<len(raw):
            if raw[pos].isspace():pos+=1;continue
            mi=instr_pat.match(raw,pos)
            if mi:
                col=mi[1]
                if col not in columns:raise ValueError("Unsupported instr column")
                lit=mi[2][1:-1].replace("''","'")
                parts.append(sql.SQL("pg_catalog.strpos({},{})").format(sql.Identifier(col),sql.Literal(lit)))
                pos=mi.end();continue
            m=TOKENS.match(raw,pos)
            if not m:raise ValueError("Unsupported expression token")
            value=m[0];pos=m.end()
            if value.startswith("'"):parts.append(sql.Literal(value[1:-1].replace("''","'")))
            elif value in columns:parts.append(sql.Identifier(value))
            elif value.upper() in WORDS:parts.append(sql.SQL(value.upper()))
            elif re.fullmatch(r"-?\d+(?:\.\d+)?|<>|>=|<=|!=|[(),=<>]",value):parts.append(sql.SQL(value))
            else:raise ValueError("Unsupported expression identifier")
        return sql.SQL(" ").join(parts)
    return expression(raw,columns)


def expression(raw,columns):
    from psycopg import sql
    pos=0;parts=[]
    while pos<len(raw):
        if raw[pos].isspace():pos+=1;continue
        m=TOKENS.match(raw,pos)
        if not m:raise ValueError("Unsupported expression token")
        value=m[0];pos=m.end()
        if value.startswith("'"):parts.append(sql.Literal(value[1:-1].replace("''","'")))
        elif value in columns:parts.append(sql.Identifier(value))
        elif value.upper() in WORDS:parts.append(sql.SQL(value.upper()))
        elif re.fullmatch(r"-?\d+(?:\.\d+)?|<>|>=|<=|!=|[(),=<>]",value):parts.append(sql.SQL(value))
        else:raise ValueError("Unsupported expression identifier")
    if not parts:raise ValueError("Empty expression")
    return sql.SQL(" ").join(parts)


def checks(ddl):
    # All current CHECK expressions use single-quoted values and bare names.
    # Skip quoted literal text when discovering keywords.
    pattern=re.compile(r"'(?:[^']|'')*'|\bCHECK\s*\(",re.I)
    pos=0
    while True:
        m=pattern.search(ddl,pos)
        if not m:return
        pos=m.end()
        if m[0].startswith("'"):continue
        start=pos;depth=1
        while pos<len(ddl) and depth:
            if ddl[pos]=="'":
                q=re.match(r"'(?:[^']|'')*'",ddl[pos:])
                if not q:raise ValueError("Unclosed literal")
                pos+=len(q[0]);continue
            if ddl[pos]=="(":depth+=1
            elif ddl[pos]==")":depth-=1
            pos+=1
        if depth:raise ValueError("Unclosed CHECK")
        yield ddl[start:pos-1]


def install_remaining(c,schema,data,details):
    from psycopg import sql
    def obj(t):return sql.Identifier(schema,t)
    def name(prefix,*v):return sql.Identifier(prefix+hashlib.sha256(repr(v).encode()).hexdigest()[:24])
    if details["trigger_digest"]!="b939f989243064c85840ede8b7f73a7bd0281fa96ad2ab647606626efe8615dd":
        raise RuntimeError("Source triggers changed; re-review semantic mappings")
    counts=Counter()
    for table,ddl in details["table_ddl"].items():
        cols={x["name"] for x in data[table]}
        for i,raw in enumerate(checks(ddl)):
            c.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} CHECK ({})").format(obj(table),name("ck_",table,i),expression(raw,cols)))
            counts["check_constraints"]+=1
        if "AUTOINCREMENT" in ddl.upper():
            pk=[x for x in data[table] if x["pk"]]
            if len(pk)!=1 or pk[0]["type"]!="bigint":raise ValueError("Unsupported AUTOINCREMENT")
            c.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} ADD GENERATED BY DEFAULT AS IDENTITY").format(obj(table),sql.Identifier(pk[0]["name"])))
            counts["identity_columns"]+=1
    for table,column,typ,raw in details["defaults"]:
        if raw.upper()=="CURRENT_TIMESTAMP" or raw.lower()=="datetime('now')":
            if typ!="text":raise ValueError("UTC text default expected")
            c.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')").format(obj(table),sql.Identifier(column)))
            counts["utc_text_defaults"]+=1
    for table,index,unique,keys,partial,ddl in details["special_indexes"]:
        columns={x["name"] for x in data[table]}
        raw_exprs=_index_key_expressions(ddl) if any(col is None for col,_,_ in keys) else []
        terms=[]
        for idx_pos,(col,desc,coll) in enumerate(keys):
            if col is None:
                if idx_pos>=len(raw_exprs):raise ValueError("Unsupported index expression")
                expr_text=re.sub(r"\s+(?:ASC|DESC)\s*$","",raw_exprs[idx_pos],flags=re.I).strip()
                m_coal=re.fullmatch(r"COALESCE\(\s*([A-Za-z_][A-Za-z_0-9]*)\s*,\s*([A-Za-z_][A-Za-z_0-9]*)\s*\)",expr_text,re.I)
                if not m_coal or m_coal[1] not in columns or m_coal[2] not in columns:
                    raise ValueError("Unsupported index expression")
                term=sql.SQL("COALESCE({},{})").format(sql.Identifier(m_coal[1]),sql.Identifier(m_coal[2]))
            elif col not in columns:raise ValueError("Unsupported index expression")
            else:
                term=sql.Identifier(col)
            if coll.upper()=="NOCASE":
                term=sql.SQL("translate({}, {}, {})").format(term,sql.Literal(ASCII_UPPER),sql.Literal(ASCII_LOWER))
                counts["ascii_nocase_keys"]+=1
            elif coll.upper()!="BINARY":raise ValueError("Unknown collation")
            # SQLite sorts NULL first ASC / last DESC.
            terms.append(sql.SQL("{} {}").format(term,sql.SQL("DESC NULLS LAST" if desc else "ASC NULLS FIRST")))
        suffix=sql.SQL("")
        if partial:
            m=re.search(r"\bWHERE\b(.*)$",ddl or "",re.I|re.S)
            if not m:raise ValueError("Missing partial predicate")
            suffix=sql.SQL(" WHERE ")+_partial_predicate(c,schema,m[1],columns)
        c.execute(sql.SQL("CREATE {}INDEX {} ON {} ({}){}").format(sql.SQL("UNIQUE " if unique else ""),name("p3idx_",table,index),obj(table),sql.SQL(",").join(terms),suffix))
        counts["special_indexes"]+=1
    # Keep the ordinary PK for FK/identity shape, plus SQLite's original
    # ASCII case-insensitive uniqueness. Do not use locale-dependent lower().
    for table,column in details.get("nocase_primary_keys",[]):
        pk=[x for x in data[table] if x["pk"]]
        if len(pk)!=1 or pk[0]["name"]!=column or pk[0]["type"]!="text":
            raise ValueError("Unsupported NOCASE primary key")
        c.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (translate({}, {}, {}))").format(
            name("p3pk_nocase_",table,column),obj(table),sql.Identifier(column),
            sql.Literal(ASCII_UPPER),sql.Literal(ASCII_LOWER)))
        counts["nocase_primary_keys"]+=1
    actual=c.execute("""SELECT count(*) FROM pg_constraint WHERE contype='c'
        AND convalidated AND connamespace=(SELECT oid FROM pg_namespace WHERE nspname=%s)""",(schema,)).fetchone()[0]
    assert actual==counts["check_constraints"]
    install_triggers(c,schema)
    counts["source_trigger_contracts"]=9
    counts["target_triggers"]=6
    return dict(counts)


def install_triggers(c,schema):
    from psycopg import sql
    s=sql.Identifier(schema)
    # All names in bodies resolved in fixed schema, no caller search_path.
    def function(name,body):
        c.execute(sql.SQL("CREATE FUNCTION {}.{}() RETURNS trigger LANGUAGE plpgsql SET search_path TO {}, pg_catalog AS {}").format(s,sql.Identifier(name),s,sql.Literal(body)))
    def trigger(name,timing,events,table,fn):
        c.execute(sql.SQL("CREATE TRIGGER {} {} {} ON {}.{} FOR EACH ROW EXECUTE FUNCTION {}.{}()").format(sql.Identifier(name),sql.SQL(timing),sql.SQL(events),s,sql.Identifier(table),s,sql.Identifier(fn)))
    function("append_only","""BEGIN RAISE EXCEPTION 'AQ-04B feedback is append-only' USING ERRCODE='23514'; END""")
    trigger("p3_feedback_immutable","BEFORE","UPDATE OR DELETE","aq04b_feedback_reviews","append_only")
    function("customer_guard","""BEGIN
      IF OLD.excluded=0 AND coalesce(OLD.merged_into,'')='' THEN
        IF TG_OP='DELETE' THEN
          IF NOT EXISTS (SELECT 1 FROM lanjing_human_account_decisions h WHERE h.customer_id=OLD.id AND h.decision='close' AND h.consumed_at IS NULL
            AND h.approved_at>=to_char(statement_timestamp() AT TIME ZONE 'UTC' - interval '5 minutes','YYYY-MM-DD HH24:MI:SS')) THEN
            RAISE EXCEPTION 'CRM Open Customer: human approval required for deletion' USING ERRCODE='23514';
          END IF;
        ELSIF ((NEW.excluded=1 AND OLD.excluded=0)
          OR (coalesce(OLD.merged_into,'')='' AND coalesce(NEW.merged_into,'')<>'')
          OR (NEW.status IN ('不再开发','无效联系人','终止开发') AND coalesce(OLD.status,'')<>coalesce(NEW.status,''))
          OR (NEW.lifecycle_state IN ('do_not_contact','stopped') AND coalesce(OLD.lifecycle_state,'') NOT IN ('do_not_contact','stopped')))
          AND NOT EXISTS (SELECT 1 FROM lanjing_human_account_decisions h WHERE h.customer_id=OLD.id AND h.consumed_at IS NULL
            AND h.approved_at>=to_char(statement_timestamp() AT TIME ZONE 'UTC' - interval '5 minutes','YYYY-MM-DD HH24:MI:SS')
            AND ((h.decision='exclude' AND NEW.excluded=1) OR (h.decision='merge' AND coalesce(NEW.merged_into,'')<>'')
            OR (h.decision='close' AND (NEW.status IN ('不再开发','无效联系人','终止开发') OR NEW.lifecycle_state IN ('do_not_contact','stopped'))))) THEN
            RAISE EXCEPTION 'CRM Open Customer: explicit human exclusion/closure approval required' USING ERRCODE='23514';
        END IF;
      END IF;
      IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
    END""")
    trigger("p3_customer_delete","BEFORE","DELETE","customers","customer_guard")
    trigger("p3_customer_update","BEFORE","UPDATE","customers","customer_guard")
    function("event_owner_snapshot","""BEGIN
       INSERT INTO activity_attribution(event_id,sales_owner_user_id,execution_actor,attribution_method)
       SELECT NEW.id,c.owner_user_id,'event_source_unverified','owner_at_event_creation'
       FROM customers c WHERE c.id=NEW.customer_id AND c.owner_user_id IS NOT NULL
       ON CONFLICT(event_id) DO NOTHING; RETURN NEW;
    END""")
    trigger("p3_event_owner","AFTER","INSERT","events","event_owner_snapshot")
    # A physical unique task row arbitrates concurrent cross-channel inserts.
    # AFTER triggers avoid creating reservations for skipped ON CONFLICT inserts.
    c.execute(sql.SQL("CREATE TABLE {}.active_task_reservations(task_id text PRIMARY KEY,channel text NOT NULL CHECK(channel IN ('email_outbox','whatsapp_outbox')),outbox_id text NOT NULL)").format(s))
    function("active_task_guard","""DECLARE old_active boolean:=false; new_active boolean:=false;
      active_states text[]:=ARRAY['draft','awaiting_approval','approved','scheduled','sending'];
      BEGIN
        IF TG_TABLE_NAME='whatsapp_outbox' THEN active_states:=array_append(active_states,'awaiting_confirmation'); END IF;
        IF TG_OP<>'INSERT' THEN old_active:=OLD.task_id IS NOT NULL AND coalesce(OLD.status=ANY(active_states),false); END IF;
        IF TG_OP<>'DELETE' THEN new_active:=NEW.task_id IS NOT NULL AND coalesce(NEW.status=ANY(active_states),false); END IF;
        IF TG_OP='UPDATE' AND old_active AND new_active THEN
          IF OLD.task_id=NEW.task_id AND OLD.id=NEW.id THEN
            IF NOT EXISTS(SELECT 1 FROM active_task_reservations WHERE task_id=OLD.task_id AND channel=TG_TABLE_NAME AND outbox_id=OLD.id) THEN
              RAISE EXCEPTION 'missing active task reservation' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
          END IF;
        END IF;
        IF old_active THEN
          DELETE FROM active_task_reservations WHERE task_id=OLD.task_id AND channel=TG_TABLE_NAME AND outbox_id=OLD.id;
          IF NOT FOUND THEN RAISE EXCEPTION 'missing active task reservation' USING ERRCODE='23514'; END IF;
        END IF;
        IF new_active THEN
          INSERT INTO active_task_reservations VALUES(NEW.task_id,TG_TABLE_NAME,NEW.id);
        END IF;
        IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
      END""")
    for table in ("email_outbox","whatsapp_outbox"):
        trigger("p3_active_task_guard","AFTER","INSERT OR UPDATE OR DELETE",table,"active_task_guard")
