WITH closed AS (
    UPDATE lib_revision r SET revoked = true
    FROM host_refs x
    WHERE x.rev=r.rev AND NOT r.revoked
      AND ($1::text IS NULL OR x.source=$1)
      AND ((x.kind,x.object_key,x.version_key)=($2,$3,$4)
           OR x.origin @> jsonb_build_array(jsonb_build_object(
               'kind',$2::text,'id',$3::text,'version',$4::text)))
    RETURNING r.rev
), emitted AS (
    INSERT INTO wrk_event(eid,rev,kind,epoch,proof)
    SELECT uuidv7()::text,rev,'revision.revoked',$5,$6 FROM closed
    RETURNING rev
)
INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof)
SELECT 'policy','revoke',rev,'closed',$5,$6 FROM emitted;
