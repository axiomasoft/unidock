-- Domain pol_: policies, holds, disputes, D12 extensions, and rollback.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE pol_version (
 spec digest PRIMARY KEY, config_sha digest NOT NULL, hook_sha digest,
 manifest jsonb NOT NULL CHECK(jsonb_typeof(manifest)='object'),
 activated_by ident NOT NULL, created timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE lib_gate ADD COLUMN policy_sha digest REFERENCES pol_version;

CREATE TABLE pol_history (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 action text NOT NULL CHECK (action IN ('activate', 'rollback')),
 from_policy digest REFERENCES pol_version,
 to_policy digest NOT NULL REFERENCES pol_version,
 from_epoch bigint NOT NULL CHECK (from_epoch > 0),
 to_epoch bigint NOT NULL CHECK (to_epoch > from_epoch),
 actor ident NOT NULL,
 reason ident NOT NULL,
 proof digest NOT NULL,
 recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON pol_history FOR EACH ROW EXECUTE FUNCTION protect();

-- Политика по умолчанию ничего не освобождает. Голос привязан к факту получения.
CREATE TABLE pol_release_vote (
 source ident, delivery_key ident, policy_sha digest REFERENCES pol_version,
 epoch bigint NOT NULL, head_snap ident NOT NULL REFERENCES lib_snapshot,
 eligible_at timestamptz NOT NULL, expires timestamptz NOT NULL,
 proof digest NOT NULL, withdrawn digest, PRIMARY KEY(source,delivery_key,policy_sha,epoch,proof),
 FOREIGN KEY(source,delivery_key) REFERENCES lib_acquisition,
 CHECK(eligible_at<expires)
);
CREATE UNIQUE INDEX one_vote ON pol_release_vote(source,delivery_key,policy_sha,epoch) WHERE withdrawn IS NULL;
CREATE INDEX vote_due ON pol_release_vote(policy_sha,epoch,eligible_at);
CREATE FUNCTION vote_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand(OLD.withdrawn IS NULL AND NEW.withdrawn IS NOT NULL,'vote closed');
 RETURN NEW;
END $$;
CREATE TRIGGER vote_close BEFORE UPDATE ON pol_release_vote FOR EACH ROW EXECUTE FUNCTION vote_guard();

CREATE TABLE pol_original_hold (
 token ident PRIMARY KEY, sha digest NOT NULL REFERENCES lib_blob, owner_id ident NOT NULL,
 reason ident NOT NULL, proof digest NOT NULL, released digest
);
CREATE INDEX held_sha ON pol_original_hold(sha) WHERE released IS NULL;

CREATE TABLE pol_retirement (
 ticket ident PRIMARY KEY, store ident NOT NULL, object_id ident NOT NULL, ver ident NOT NULL,
 epoch bigint NOT NULL, policy_sha digest NOT NULL REFERENCES pol_version,
 decision digest NOT NULL, completed digest,
 recovery_floor text NOT NULL CHECK(recovery_floor IN ('reparse_original','recheck_layer','replay_consumer','orphan')),
 UNIQUE(store,object_id,ver), FOREIGN KEY(store,object_id,ver) REFERENCES lib_replica
);
CREATE INDEX need_inspection ON pol_retirement(ticket) WHERE completed IS NULL;

CREATE TABLE pol_finding (
 issue ident PRIMARY KEY, reporter ident NOT NULL, command ident NOT NULL,
 snap ident NOT NULL REFERENCES lib_snapshot, root ident NOT NULL,
 kind text NOT NULL CHECK(kind IN ('source','reader','ocr','analysis','consumer','unknown')),
 proof digest NOT NULL, state text NOT NULL CHECK(state IN ('open','checking','blocked','fixed','dismissed')),
 replacement ident REFERENCES lib_snapshot, resolution digest,
 UNIQUE(reporter,command),
 CHECK((state IN ('fixed','dismissed'))=(resolution IS NOT NULL))
);
CREATE INDEX finding_scope ON pol_finding(snap,state);

-- Ориентированные зависимости выпуска. ID внутри слепка включают метод и версию.
CREATE TABLE pol_influence (
 snap ident REFERENCES lib_snapshot, basis ident, result ident, reason ident NOT NULL,
 PRIMARY KEY(snap,basis,result), CHECK(basis<>result)
);
CREATE INDEX upstream ON pol_influence(snap,result);

CREATE TABLE pol_affected_node (
 issue ident REFERENCES pol_finding, node ident, PRIMARY KEY(issue,node)
);
CREATE INDEX by_node ON pol_affected_node(node,issue);

CREATE TABLE pol_quality_change (
 eid ident PRIMARY KEY REFERENCES wrk_event, issue ident NOT NULL REFERENCES pol_finding,
 state text NOT NULL CHECK(state IN ('open','checking','blocked','fixed','dismissed')), proof digest NOT NULL
);
CREATE INDEX changes_for_issue ON pol_quality_change(issue);

CREATE TABLE pol_extension_registration (
 spec digest PRIMARY KEY REFERENCES lib_handler,
 family ident NOT NULL,
 version ident NOT NULL,
 kind text NOT NULL CHECK (kind IN ('rust_handler', 'local_ipc', 'domain_module')),
 rules_version ident NOT NULL,
 result_schema ident NOT NULL,
 narrowing_only boolean NOT NULL DEFAULT true CHECK (narrowing_only = true),
 registered_by ident NOT NULL,
 registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE (family, version)
);

-- Старый запрос change_replica не даёт обойти новое требование квитанции.
CREATE FUNCTION check_retirement() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand((OLD.state,NEW.state) IN (('held','lost'),('held','retiring'),('retiring','removed')),'replica transition');
 IF NEW.state IN ('retiring','removed') THEN
   PERFORM demand(NEW.kind='managed' AND EXISTS(
    SELECT FROM pol_retirement t WHERE (t.store,t.object_id,t.ver)=(NEW.store,NEW.object_id,NEW.ver)
     AND ((NEW.state='retiring' AND OLD.state='held' AND t.completed IS NULL)
       OR (NEW.state='removed' AND OLD.state='retiring' AND t.completed IS NOT NULL))),'ticket required');
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER check_disposal BEFORE UPDATE ON lib_replica FOR EACH ROW EXECUTE FUNCTION check_retirement();

-- Старые голоса не оживают при возврате прежнего head или смене условий.
CREATE FUNCTION invalidate_votes() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
 IF TG_TABLE_NAME='pol_original_hold' THEN h:=NEW.sha;
 ELSIF TG_TABLE_NAME='pol_finding' THEN
   SELECT r.sha INTO STRICT h FROM lib_snapshot s JOIN lib_revision r USING(rev) WHERE s.snap=NEW.snap;
 ELSE SELECT r.sha INTO STRICT h FROM lib_revision r WHERE r.rev=NEW.rev;
 END IF;
 UPDATE pol_release_vote z SET withdrawn=sha256(convert_to(TG_TABLE_NAME || '/' || pg_current_xact_id()::text,'UTF8'))
 FROM lib_acquisition a JOIN lib_revision r USING(rev) WHERE r.sha=h AND z.source=a.source
  AND z.delivery_key=a.delivery_key AND z.withdrawn IS NULL;
 RETURN NEW;
END $$;
CREATE TRIGGER expire_head AFTER INSERT OR UPDATE OF snap ON lib_head FOR EACH ROW EXECUTE FUNCTION invalidate_votes();
CREATE TRIGGER expire_hold AFTER INSERT ON pol_original_hold FOR EACH ROW EXECUTE FUNCTION invalidate_votes();
CREATE TRIGGER expire_issue AFTER INSERT ON pol_finding FOR EACH ROW EXECUTE FUNCTION invalidate_votes();

-- Сначала gate SHARE, затем общий blob. Внешнее чтение требует keep_source до открытия.
CREATE FUNCTION pin_build() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
 PERFORM FROM lib_gate WHERE ready FOR SHARE; PERFORM demand(FOUND,'closed');
 SELECT r.sha INTO STRICT h FROM lib_revision r JOIN lib_blob b USING(sha) WHERE r.rev=NEW.rev FOR SHARE OF b;
 PERFORM demand(path_ok(NEW.rev) AND (EXISTS(SELECT FROM lib_replica WHERE sha=h AND state='held')
   OR EXISTS(SELECT FROM lib_head d JOIN lib_block b USING(snap) WHERE d.rev=NEW.rev AND b.codec='png1')),'no basis');
 RETURN NEW;
END $$;
CREATE TRIGGER pin_build BEFORE INSERT ON lib_snapshot FOR EACH ROW EXECUTE FUNCTION pin_build();

CREATE FUNCTION keep_source(e bigint,t ident,h digest,owner_key ident,cause ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM FROM lib_blob WHERE sha=h FOR UPDATE; PERFORM demand(FOUND,'missing blob');
 IF EXISTS(SELECT FROM pol_original_hold WHERE token=t) THEN
   PERFORM demand(EXISTS(SELECT FROM pol_original_hold WHERE token=t AND sha=h AND owner_id=owner_key
     AND reason=cause AND proof=p AND released IS NULL),'hold conflict'); RETURN;
 END IF;
 PERFORM demand(EXISTS(SELECT FROM lib_replica WHERE sha=h AND state='held'),'unavailable');
 INSERT INTO pol_original_hold VALUES(t,h,owner_key,cause,p,NULL);
END $$;

CREATE FUNCTION release_hold(e bigint,t ident,actor_id ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM FROM lib_blob WHERE sha=(SELECT sha FROM pol_original_hold WHERE token=t) FOR UPDATE; PERFORM demand(FOUND,'missing blob');
 UPDATE pol_original_hold SET released=p WHERE token=t AND owner_id=actor_id AND released IS NULL;
 IF NOT FOUND THEN PERFORM demand(EXISTS(SELECT FROM pol_original_hold
  WHERE token=t AND owner_id=actor_id AND released=p),'hold conflict'); END IF;
END $$;

-- true только на новой записи. Даже тогда до внешнего действия дождаться COMMIT.
CREATE FUNCTION arm_retirement(e bigint,pol digest,t ident,st ident,obj ident,v ident,p digest,floor_id text DEFAULT 'reparse_original')
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE x lib_replica; at_time timestamptz;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e AND policy_sha=pol FOR SHARE;
 PERFORM demand(FOUND,'stale policy');
 PERFORM FROM lib_blob WHERE sha=(SELECT sha FROM lib_replica WHERE (store,object_id,ver)=(st,obj,v)) FOR UPDATE;
 IF EXISTS(SELECT FROM pol_retirement WHERE ticket=t) THEN
   PERFORM demand(EXISTS(SELECT FROM pol_retirement WHERE ticket=t AND decision=p AND recovery_floor=floor_id AND
      (store,object_id,ver,policy_sha,epoch)=(st,obj,v,pol,e)),'ticket conflict');
   RETURN false;
 END IF;
 SELECT * INTO STRICT x FROM lib_replica WHERE (store,object_id,ver)=(st,obj,v) FOR UPDATE;
 at_time:=clock_timestamp();
 PERFORM demand(x.kind='managed' AND x.state='held' AND x.retain_to<=at_time,'protected replica');
 PERFORM demand(NOT EXISTS(SELECT FROM pol_original_hold WHERE sha=x.sha AND released IS NULL),'held');
 PERFORM demand(NOT EXISTS(SELECT FROM lib_revision r JOIN lib_snapshot s USING(rev)
  WHERE r.sha=x.sha AND (s.state='building' OR EXISTS(SELECT FROM wrk_job j WHERE j.snap=s.snap
    AND j.state IN ('leased','reconcile')))),'active work');
 IF floor_id='orphan' THEN
   PERFORM demand(NOT EXISTS(SELECT FROM lib_revision WHERE sha=x.sha)
    AND EXISTS(SELECT FROM lib_audit WHERE action='orphan_verified' AND object_id=t AND proof=p AND epoch=e
     AND decision='detached'),'not orphan');
 ELSE
 PERFORM demand(EXISTS(SELECT FROM lib_revision WHERE sha=x.sha)
  AND NOT EXISTS(SELECT FROM lib_revision r
    LEFT JOIN lib_head h ON h.rev=r.rev LEFT JOIN lib_snapshot s ON s.snap=h.snap
    LEFT JOIN lib_acquisition a ON a.rev=r.rev
    LEFT JOIN pol_release_vote z ON z.source=a.source AND z.delivery_key=a.delivery_key
      AND z.withdrawn IS NULL AND z.epoch=e AND z.policy_sha=pol AND z.head_snap=h.snap
      AND z.eligible_at<=at_time AND at_time<z.expires
    WHERE r.sha=x.sha AND (r.retain_to>at_time OR a.retain_to>at_time OR z.proof IS NULL OR s.state IS DISTINCT FROM 'sealed'
      OR s.inventory IS DISTINCT FROM 'complete'
      OR EXISTS(SELECT FROM lib_part b WHERE b.snap=s.snap AND b.state='gap')
      OR EXISTS(SELECT FROM pol_finding f JOIN lib_snapshot u ON u.snap=f.snap WHERE u.rev=r.rev
           AND f.state IN ('open','checking','blocked')))),'incomplete release');
 -- Политика по умолчанию требует сохранения оригинала. Более слабый класс только явно.
 PERFORM demand((floor_id='reparse_original' AND EXISTS(SELECT FROM lib_replica y WHERE y.sha=x.sha
   AND (y.store,y.object_id,y.ver)<>(st,obj,v) AND y.state='held' AND y.retain_to>at_time))
 OR (floor_id IN ('recheck_layer','replay_consumer') AND EXISTS(SELECT FROM pol_version
   WHERE spec=pol AND manifest->>'minimum_recovery'=floor_id)
   AND NOT EXISTS(SELECT FROM lib_revision r JOIN lib_head h USING(rev) WHERE r.sha=x.sha AND
    ((floor_id='replay_consumer' AND (NOT EXISTS(SELECT FROM lib_part b WHERE b.snap=h.snap) OR
        EXISTS(SELECT FROM lib_part b WHERE b.snap=h.snap AND b.locator->>'kind' IS DISTINCT FROM 'sheet')))
     OR (floor_id='recheck_layer' AND (NOT EXISTS(SELECT FROM lib_part b WHERE b.snap=h.snap AND b.locator->>'kind'='page')
       OR EXISTS(SELECT FROM lib_part b WHERE b.snap=h.snap AND b.locator->>'kind'='page' AND NOT EXISTS(
          SELECT FROM lib_block l WHERE l.snap=b.snap AND l.part=b.part AND l.codec='png1'))))))),'recovery floor');
 END IF;
 INSERT INTO pol_retirement VALUES(t,st,obj,v,e,pol,p,NULL,floor_id);
 UPDATE lib_replica SET state='retiring' WHERE (store,object_id,ver)=(st,obj,v);
 INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof) VALUES('retention','dispose',t,'armed',e,p);
 RETURN true;
END $$;

CREATE FUNCTION finish_retirement(t ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x pol_retirement;
BEGIN
 PERFORM FROM lib_gate FOR UPDATE;
 SELECT * INTO STRICT x FROM pol_retirement WHERE ticket=t FOR UPDATE;
 IF x.completed IS NOT NULL THEN PERFORM demand(x.completed=p,'proof conflict'); RETURN; END IF;
 UPDATE pol_retirement SET completed=p WHERE ticket=t;
 UPDATE lib_replica SET state='removed' WHERE (store,object_id,ver)=(x.store,x.object_id,x.ver) AND state='retiring';
 PERFORM demand(FOUND,'unexpected state');
END $$;

CREATE FUNCTION quality_event(k ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x pol_finding; id ident:=uuidv7()::text;
BEGIN
 SELECT * INTO STRICT x FROM pol_finding WHERE issue=k;
 INSERT INTO wrk_event(eid,rev,snap,kind,epoch,proof)
  SELECT id,s.rev,s.snap,'quality.changed',g.epoch,p FROM lib_snapshot s CROSS JOIN lib_gate g WHERE s.snap=x.snap;
 INSERT INTO pol_quality_change VALUES(id,k,x.state,p);
END $$;

CREATE FUNCTION report_issue(e bigint,k ident,who ident,cmd ident,s ident,node_id ident,category text,p digest)
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE x pol_finding;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 PERFORM demand(EXISTS(SELECT FROM lib_snapshot WHERE snap=s AND state='sealed' AND path_ok(rev)),'denied');
 SELECT * INTO x FROM pol_finding WHERE reporter=who AND command=cmd;
 IF FOUND THEN
   PERFORM demand((x.snap,x.root,x.kind,x.proof)=(s,node_id,category,p),'issue conflict');
   RETURN x.issue;
 END IF;
 -- Неизвестный корень или неполный граф переводит координатор в режим '*'.
 INSERT INTO pol_finding VALUES(k,who,cmd,s,node_id,category,p,'open',NULL,NULL);
 WITH RECURSIVE reach(n) AS (
  SELECT node_id::text COLLATE "C" UNION
  SELECT d.result::text COLLATE "C" FROM pol_influence d JOIN reach z ON z.n=d.basis WHERE d.snap=s)
 INSERT INTO pol_affected_node SELECT k,n FROM reach UNION
 SELECT k,'*' WHERE node_id='*' OR NOT EXISTS(SELECT FROM pol_influence WHERE snap=s AND basis=node_id);
 UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
 PERFORM quality_event(k,p);
 RETURN k;
END $$;

-- Закрывается ровно один дефект. Старый снимок остаётся помеченным при fixed.
CREATE FUNCTION resolve_issue(e bigint,k ident,final_state text,next_s ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x pol_finding; r ident;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT * INTO STRICT x FROM pol_finding WHERE issue=k FOR UPDATE;
 IF x.state IN ('fixed','dismissed') THEN
   PERFORM demand((x.state,x.replacement,x.resolution) IS NOT DISTINCT FROM
    (final_state,next_s,p),'resolution conflict'); RETURN;
 END IF;
 PERFORM demand(final_state IN ('fixed','dismissed','checking','blocked'),'bad transition');
 SELECT rev INTO STRICT r FROM lib_snapshot WHERE snap=x.snap;
 IF x.kind IN ('reader','ocr') AND final_state='fixed' THEN
  PERFORM demand(next_s<>x.snap AND EXISTS(SELECT FROM lib_snapshot s WHERE s.snap=next_s AND s.rev=r
   AND s.inventory='complete' AND s.state='sealed' AND NOT EXISTS
    (SELECT FROM lib_part b WHERE b.snap=s.snap AND b.state='gap')),'unverified replacement');
  PERFORM demand(NOT EXISTS(SELECT FROM pol_finding f WHERE f.snap IN (x.snap,next_s) AND f.issue<>k
       AND f.kind<>'consumer' AND f.state IN ('open','checking','blocked')),'other finding');
  IF EXISTS(SELECT FROM lib_head WHERE rev=r AND snap=x.snap) THEN PERFORM promote(e,r,next_s,x.snap);
  ELSE PERFORM demand(EXISTS(SELECT FROM lib_head WHERE rev=r AND snap=next_s),'historical replacement'); END IF;
 ELSE
  PERFORM demand(next_s IS NULL AND (final_state<>'fixed' OR x.kind IN ('consumer','analysis')),'requires reclassification');
 END IF;
 UPDATE pol_finding SET state=final_state,replacement=next_s,
  resolution=CASE WHEN final_state IN ('fixed','dismissed') THEN p END WHERE issue=k;
 UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
 PERFORM quality_event(k,p);
END $$;

-- Два одновременных дефекта одного источника нельзя закрывать по очереди сменой одного head.
CREATE FUNCTION resolve_layers(e bigint,s ident,ids ident[],next_s ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE r ident; k ident;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT rev INTO STRICT r FROM lib_snapshot WHERE snap=s;
 PERFORM demand(cardinality(ids)>0 AND EXISTS(SELECT FROM pol_finding WHERE issue=ANY(ids) AND kind IN ('reader','ocr')) AND cardinality(ids)=(SELECT count(*) FROM pol_finding f
   WHERE f.snap=s AND f.kind IN ('reader','ocr','analysis') AND f.issue=ANY(ids)),'bad group');
 IF NOT EXISTS(SELECT FROM pol_finding f WHERE f.issue=ANY(ids)
     AND (f.state,f.replacement,f.resolution) IS DISTINCT FROM ('fixed'::text,next_s,p)) THEN RETURN; END IF;
 PERFORM demand(next_s<>s AND EXISTS(SELECT FROM lib_snapshot n WHERE n.snap=next_s AND n.rev=r
   AND n.inventory='complete' AND n.state='sealed' AND NOT EXISTS
    (SELECT FROM lib_part b WHERE b.snap=n.snap AND b.state='gap')),'unverified replacement');
 PERFORM demand((SELECT count(*) FROM pol_finding f WHERE f.issue=ANY(ids) AND f.state IN ('open','checking','blocked'))=cardinality(ids)
    AND NOT EXISTS(SELECT FROM pol_finding f WHERE f.snap IN (s,next_s) AND NOT(f.issue=ANY(ids))
        AND f.kind<>'consumer' AND f.state IN ('open','checking','blocked')),'group changed');
 IF EXISTS(SELECT FROM lib_head WHERE rev=r AND snap=s) THEN PERFORM promote(e,r,next_s,s);
 ELSE PERFORM demand(EXISTS(SELECT FROM lib_head WHERE rev=r AND snap=next_s),'historical replacement'); END IF;
 UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
 FOREACH k IN ARRAY ids LOOP
    UPDATE pol_finding SET state='fixed',replacement=next_s,resolution=p WHERE issue=k;
    PERFORM quality_event(k,p);
 END LOOP;
END $$;

CREATE FUNCTION guard_promotion() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand(NOT EXISTS(SELECT FROM pol_finding f WHERE f.snap=NEW.snap
     AND f.kind IN ('source','reader','ocr','unknown') AND f.state<>'dismissed'),'invalid destination');
 RETURN NEW;
END $$;
CREATE TRIGGER clean_head BEFORE INSERT OR UPDATE OF snap ON lib_head FOR EACH ROW EXECUTE FUNCTION guard_promotion();

CREATE VIEW invalid_output AS
 SELECT f.snap,a.node,f.issue FROM pol_finding f JOIN pol_affected_node a USING(issue) WHERE f.state<>'dismissed';

-- Не допускать новый результат от признанного проблемным основания в том же слепке.
CREATE FUNCTION clean_basis() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE ready FOR SHARE;
 PERFORM demand(FOUND AND NOT EXISTS(SELECT FROM invalid_output i WHERE i.snap=NEW.snap
     AND i.node IN ('*',NEW.basis,NEW.result)),'tainted input');
 RETURN NEW;
END $$;
CREATE TRIGGER guard_edge BEFORE INSERT ON pol_influence FOR EACH ROW EXECUTE FUNCTION clean_basis();

-- Запрет на старые выходы, включая fixed. Без доказанной карты запрещён весь слепок.
CREATE FUNCTION readable(s ident,a ident DEFAULT NULL) RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT NOT EXISTS(SELECT FROM invalid_output i JOIN pol_finding f USING(issue)
  WHERE i.snap=s AND (i.node='*' OR (a IS NULL AND (f.kind IN ('reader','ocr','source','unknown')
    OR EXISTS(SELECT FROM lib_anchor z WHERE z.snap=s AND z.ref=i.node)))
  OR i.node=a OR i.node IN (SELECT z.ref FROM lib_anchor z JOIN lib_anchor u USING(snap,part,n)
      WHERE u.snap=s AND u.ref=a)))
$$;

CREATE FUNCTION register_extension(
 e bigint,
 h_spec digest,
 h_family ident,
 h_version ident,
 h_kind text,
 h_rules ident,
 h_schema ident,
 h_manifest jsonb,
 actor_id ident
) RETURNS digest
LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 PERFORM demand(h_kind IN ('rust_handler', 'local_ipc', 'domain_module'), 'bad extension kind');
 PERFORM demand(jsonb_typeof(h_manifest) = 'object', 'bad manifest');
 INSERT INTO lib_handler (spec, family, version, kind, manifest, status)
 VALUES (h_spec, h_family, h_version, 'profile', h_manifest, 'enabled')
 ON CONFLICT (spec) DO NOTHING;
 IF EXISTS (SELECT FROM pol_extension_registration WHERE spec = h_spec) THEN
  PERFORM demand(
   EXISTS (
    SELECT FROM pol_extension_registration
    WHERE spec = h_spec AND family = h_family AND version = h_version
      AND kind = h_kind AND rules_version = h_rules AND result_schema = h_schema
   ),
   'extension conflict'
  );
  RETURN h_spec;
 END IF;
 INSERT INTO pol_extension_registration (spec, family, version, kind, rules_version, result_schema, narrowing_only, registered_by)
 VALUES (h_spec, h_family, h_version, h_kind, h_rules, h_schema, true, actor_id);
 INSERT INTO lib_audit (actor, action, object_id, decision, epoch, proof)
 VALUES (actor_id, 'extension_register', h_family, 'enabled', e, h_spec);
 RETURN h_spec;
END $$;

-- Rolling back policy MUST strictly advance epoch so no stale permit can survive (D12).
CREATE FUNCTION rollback_policy(
 e bigint,
 target_pol digest,
 actor_id ident,
 w ident,
 why ident,
 p digest
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
 current_pol digest;
 next_epoch bigint;
BEGIN
 SELECT policy_sha INTO current_pol FROM lib_gate WHERE singleton AND ready AND epoch = e FOR UPDATE;
 PERFORM demand(FOUND, 'stale policy');
 PERFORM demand(EXISTS (SELECT FROM pol_version WHERE spec = target_pol), 'unknown policy');
 next_epoch := e + 1;
 UPDATE lib_gate
 SET epoch = next_epoch,
     catalog_epoch = catalog_epoch + 1,
     policy_sha = target_pol,
     watermark = w
 WHERE singleton;
 UPDATE pol_release_vote
 SET withdrawn = p
 WHERE withdrawn IS NULL;
 INSERT INTO pol_history (action, from_policy, to_policy, from_epoch, to_epoch, actor, reason, proof)
 VALUES ('rollback', current_pol, target_pol, e, next_epoch, actor_id, why, p);
 INSERT INTO lib_audit (actor, action, object_id, decision, epoch, proof)
 VALUES (actor_id, 'policy_rollback', why, 'bumped', next_epoch, p);
 RETURN next_epoch;
END $$;
COMMIT;
