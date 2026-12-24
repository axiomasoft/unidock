-- P03.1. Дополнение к 01–04 + 06. Только проект для временной БД PG19.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE policy_version(
 spec digest PRIMARY KEY, config_sha digest NOT NULL, hook_sha digest,
 manifest jsonb NOT NULL CHECK(jsonb_typeof(manifest)='object'),
 activated_by ident NOT NULL, created timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE gate ADD COLUMN policy_sha digest REFERENCES policy_version;
-- Политика по умолчанию ничего не освобождает. Голос привязан к факту получения.
CREATE TABLE release_vote(
 source ident, delivery_key ident, policy_sha digest REFERENCES policy_version,
 epoch bigint NOT NULL, head_snap ident NOT NULL REFERENCES snapshot,
 eligible_at timestamptz NOT NULL, expires timestamptz NOT NULL,
 proof digest NOT NULL, withdrawn digest, PRIMARY KEY(source,delivery_key,policy_sha,epoch,proof),
 FOREIGN KEY(source,delivery_key) REFERENCES acquisition,
 CHECK(eligible_at<expires)
);
CREATE UNIQUE INDEX one_vote ON release_vote(source,delivery_key,policy_sha,epoch) WHERE withdrawn IS NULL;
CREATE INDEX vote_due ON release_vote(policy_sha,epoch,eligible_at);
CREATE FUNCTION vote_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand(OLD.withdrawn IS NULL AND NEW.withdrawn IS NOT NULL,'vote closed');
 RETURN NEW;
END $$;
CREATE TRIGGER vote_close BEFORE UPDATE ON release_vote FOR EACH ROW EXECUTE FUNCTION vote_guard();
CREATE TABLE original_hold(
 token ident PRIMARY KEY, sha digest NOT NULL REFERENCES blob, owner_id ident NOT NULL,
 reason ident NOT NULL, proof digest NOT NULL, released digest
);
CREATE INDEX held_sha ON original_hold(sha) WHERE released IS NULL;
CREATE TABLE retirement(
 ticket ident PRIMARY KEY, store ident NOT NULL, object_id ident NOT NULL, ver ident NOT NULL,
 epoch bigint NOT NULL, policy_sha digest NOT NULL REFERENCES policy_version,
 decision digest NOT NULL, completed digest,
 recovery_floor text NOT NULL CHECK(recovery_floor IN ('reparse_original','recheck_layer','replay_consumer','orphan')),
 UNIQUE(store,object_id,ver), FOREIGN KEY(store,object_id,ver) REFERENCES replica
);
CREATE INDEX need_inspection ON retirement(ticket) WHERE completed IS NULL;
CREATE TABLE finding(
 issue ident PRIMARY KEY, reporter ident NOT NULL, command ident NOT NULL,
 snap ident NOT NULL REFERENCES snapshot, root ident NOT NULL,
 kind text NOT NULL CHECK(kind IN ('source','reader','ocr','analysis','consumer','unknown')),
 proof digest NOT NULL, state text NOT NULL CHECK(state IN ('open','checking','blocked','fixed','dismissed')),
 replacement ident REFERENCES snapshot, resolution digest,
 UNIQUE(reporter,command),
 CHECK((state IN ('fixed','dismissed'))=(resolution IS NOT NULL))
);
CREATE INDEX finding_scope ON finding(snap,state);
-- Ориентированные зависимости выпуска. ID внутри слепка включают метод и версию.
CREATE TABLE influence(
 snap ident REFERENCES snapshot, basis ident, result ident, reason ident NOT NULL,
 PRIMARY KEY(snap,basis,result), CHECK(basis<>result)
);
CREATE INDEX upstream ON influence(snap,result);
CREATE TABLE affected_node(
 issue ident REFERENCES finding, node ident, PRIMARY KEY(issue,node)
);
CREATE INDEX by_node ON affected_node(node,issue);
-- Тот же транспорт event/delivery. Требуется согласованная версия wire с новым видом события.
ALTER TABLE event DROP CONSTRAINT event_kind_check;
ALTER TABLE event ADD CONSTRAINT event_kind_check CHECK(kind IN
 ('revision.added','revision.revoked','block.stored','snapshot.sealed','head.promoted','run.updated','quality.changed'));
CREATE TABLE quality_change(
 eid ident PRIMARY KEY REFERENCES event, issue ident NOT NULL REFERENCES finding,
 state text NOT NULL CHECK(state IN ('open','checking','blocked','fixed','dismissed')), proof digest NOT NULL
);
CREATE INDEX changes_for_issue ON quality_change(issue);
-- Старый запрос change_replica не даёт обойти новое требование квитанции.
CREATE FUNCTION check_retirement() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand((OLD.state,NEW.state) IN (('held','lost'),('held','retiring'),('retiring','removed')),'replica transition');
 IF NEW.state IN ('retiring','removed') THEN
   PERFORM demand(NEW.kind='managed' AND EXISTS(
    SELECT FROM retirement t WHERE (t.store,t.object_id,t.ver)=(NEW.store,NEW.object_id,NEW.ver)
     AND ((NEW.state='retiring' AND OLD.state='held' AND t.completed IS NULL)
       OR (NEW.state='removed' AND OLD.state='retiring' AND t.completed IS NOT NULL))),'ticket required');
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER check_disposal BEFORE UPDATE ON replica FOR EACH ROW EXECUTE FUNCTION check_retirement();
-- Старые голоса не оживают при возврате прежнего head или смене условий.
CREATE FUNCTION invalidate_votes() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
 IF TG_TABLE_NAME='original_hold' THEN h:=NEW.sha;
 ELSIF TG_TABLE_NAME='finding' THEN
   SELECT r.sha INTO STRICT h FROM snapshot s JOIN revision r USING(rev) WHERE s.snap=NEW.snap;
 ELSE SELECT r.sha INTO STRICT h FROM revision r WHERE r.rev=NEW.rev;
 END IF;
 UPDATE release_vote z SET withdrawn=sha256(convert_to(TG_TABLE_NAME || '/' || pg_current_xact_id()::text,'UTF8'))
 FROM acquisition a JOIN revision r USING(rev) WHERE r.sha=h AND z.source=a.source
  AND z.delivery_key=a.delivery_key AND z.withdrawn IS NULL;
 RETURN NEW;
END $$;
CREATE TRIGGER expire_head AFTER INSERT OR UPDATE OF snap ON head FOR EACH ROW EXECUTE FUNCTION invalidate_votes();
CREATE TRIGGER expire_hold AFTER INSERT ON original_hold FOR EACH ROW EXECUTE FUNCTION invalidate_votes();
CREATE TRIGGER expire_issue AFTER INSERT ON finding FOR EACH ROW EXECUTE FUNCTION invalidate_votes();
-- Сначала gate SHARE, затем общий blob. Внешнее чтение требует keep_source до открытия.
CREATE FUNCTION pin_build() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
 PERFORM FROM gate WHERE ready FOR SHARE; PERFORM demand(FOUND,'closed');
 SELECT r.sha INTO STRICT h FROM revision r JOIN blob b USING(sha) WHERE r.rev=NEW.rev FOR SHARE OF b;
 PERFORM demand(path_ok(NEW.rev) AND (EXISTS(SELECT FROM replica WHERE sha=h AND state='held')
   OR EXISTS(SELECT FROM head d JOIN block b USING(snap) WHERE d.rev=NEW.rev AND b.codec='png1')),'no basis');
 RETURN NEW;
END $$;
CREATE TRIGGER pin_build BEFORE INSERT ON snapshot FOR EACH ROW EXECUTE FUNCTION pin_build();
CREATE FUNCTION keep_source(e bigint,t ident,h digest,owner_key ident,cause ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM FROM blob WHERE sha=h FOR UPDATE; PERFORM demand(FOUND,'missing blob');
 IF EXISTS(SELECT FROM original_hold WHERE token=t) THEN
   PERFORM demand(EXISTS(SELECT FROM original_hold WHERE token=t AND sha=h AND owner_id=owner_key
     AND reason=cause AND proof=p AND released IS NULL),'hold conflict'); RETURN;
 END IF;
 PERFORM demand(EXISTS(SELECT FROM replica WHERE sha=h AND state='held'),'unavailable');
 INSERT INTO original_hold VALUES(t,h,owner_key,cause,p,NULL);
END $$;
CREATE FUNCTION release_hold(e bigint,t ident,actor_id ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM FROM blob WHERE sha=(SELECT sha FROM original_hold WHERE token=t) FOR UPDATE; PERFORM demand(FOUND,'missing blob');
 UPDATE original_hold SET released=p WHERE token=t AND owner_id=actor_id AND released IS NULL;
 IF NOT FOUND THEN PERFORM demand(EXISTS(SELECT FROM original_hold
  WHERE token=t AND owner_id=actor_id AND released=p),'hold conflict'); END IF;
END $$;
-- true только на новой записи. Даже тогда до внешнего действия дождаться COMMIT.
CREATE FUNCTION arm_retirement(e bigint,pol digest,t ident,st ident,obj ident,v ident,p digest,floor_id text DEFAULT 'reparse_original')
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE x replica; at_time timestamptz;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e AND policy_sha=pol FOR SHARE;
 PERFORM demand(FOUND,'stale policy');
 PERFORM FROM blob WHERE sha=(SELECT sha FROM replica WHERE (store,object_id,ver)=(st,obj,v)) FOR UPDATE;
 IF EXISTS(SELECT FROM retirement WHERE ticket=t) THEN
   PERFORM demand(EXISTS(SELECT FROM retirement WHERE ticket=t AND decision=p AND recovery_floor=floor_id AND
      (store,object_id,ver,policy_sha,epoch)=(st,obj,v,pol,e)),'ticket conflict');
   RETURN false;
 END IF;
 SELECT * INTO STRICT x FROM replica WHERE (store,object_id,ver)=(st,obj,v) FOR UPDATE;
 at_time:=clock_timestamp();
 PERFORM demand(x.kind='managed' AND x.state='held' AND x.retain_to<=at_time,'protected replica');
 PERFORM demand(NOT EXISTS(SELECT FROM original_hold WHERE sha=x.sha AND released IS NULL),'held');
 PERFORM demand(NOT EXISTS(SELECT FROM revision r JOIN snapshot s USING(rev)
  WHERE r.sha=x.sha AND (s.state='building' OR EXISTS(SELECT FROM job j WHERE j.snap=s.snap
    AND j.state IN ('leased','reconcile')))),'active work');
 IF floor_id='orphan' THEN
   PERFORM demand(NOT EXISTS(SELECT FROM revision WHERE sha=x.sha)
    AND EXISTS(SELECT FROM audit WHERE action='orphan_verified' AND object_id=t AND proof=p AND epoch=e
     AND decision='detached'),'not orphan');
 ELSE
 PERFORM demand(EXISTS(SELECT FROM revision WHERE sha=x.sha)
  AND NOT EXISTS(SELECT FROM revision r
    LEFT JOIN head h ON h.rev=r.rev LEFT JOIN snapshot s ON s.snap=h.snap
    LEFT JOIN acquisition a ON a.rev=r.rev
    LEFT JOIN release_vote z ON z.source=a.source AND z.delivery_key=a.delivery_key
      AND z.withdrawn IS NULL AND z.epoch=e AND z.policy_sha=pol AND z.head_snap=h.snap
      AND z.eligible_at<=at_time AND at_time<z.expires
    WHERE r.sha=x.sha AND (r.retain_to>at_time OR a.retain_to>at_time OR z.proof IS NULL OR s.state IS DISTINCT FROM 'sealed'
      OR s.inventory IS DISTINCT FROM 'complete'
      OR EXISTS(SELECT FROM part b WHERE b.snap=s.snap AND b.state='gap')
      OR EXISTS(SELECT FROM finding f JOIN snapshot u ON u.snap=f.snap WHERE u.rev=r.rev
           AND f.state IN ('open','checking','blocked')))),'incomplete release');
 -- Политика по умолчанию требует сохранения оригинала. Более слабый класс только явно.
 PERFORM demand((floor_id='reparse_original' AND EXISTS(SELECT FROM replica y WHERE y.sha=x.sha
   AND (y.store,y.object_id,y.ver)<>(st,obj,v) AND y.state='held' AND y.retain_to>at_time))
 OR (floor_id IN ('recheck_layer','replay_consumer') AND EXISTS(SELECT FROM policy_version
   WHERE spec=pol AND manifest->>'minimum_recovery'=floor_id)
   AND NOT EXISTS(SELECT FROM revision r JOIN head h USING(rev) WHERE r.sha=x.sha AND
    ((floor_id='replay_consumer' AND (NOT EXISTS(SELECT FROM part b WHERE b.snap=h.snap) OR
        EXISTS(SELECT FROM part b WHERE b.snap=h.snap AND b.locator->>'kind' IS DISTINCT FROM 'sheet')))
     OR (floor_id='recheck_layer' AND (NOT EXISTS(SELECT FROM part b WHERE b.snap=h.snap AND b.locator->>'kind'='page')
       OR EXISTS(SELECT FROM part b WHERE b.snap=h.snap AND b.locator->>'kind'='page' AND NOT EXISTS(
          SELECT FROM block l WHERE l.snap=b.snap AND l.part=b.part AND l.codec='png1'))))))),'recovery floor');
 END IF;
 INSERT INTO retirement VALUES(t,st,obj,v,e,pol,p,NULL,floor_id);
 UPDATE replica SET state='retiring' WHERE (store,object_id,ver)=(st,obj,v);
 INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES('retention','dispose',t,'armed',e,p);
 RETURN true;
END $$;
CREATE FUNCTION finish_retirement(t ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x retirement;
BEGIN
 PERFORM FROM gate FOR UPDATE;
 SELECT * INTO STRICT x FROM retirement WHERE ticket=t FOR UPDATE;
 IF x.completed IS NOT NULL THEN PERFORM demand(x.completed=p,'proof conflict'); RETURN; END IF;
 UPDATE retirement SET completed=p WHERE ticket=t;
 UPDATE replica SET state='removed' WHERE (store,object_id,ver)=(x.store,x.object_id,x.ver) AND state='retiring';
 PERFORM demand(FOUND,'unexpected state');
END $$;
CREATE FUNCTION quality_event(k ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x finding; id ident:=uuidv7()::text;
BEGIN
 SELECT * INTO STRICT x FROM finding WHERE issue=k;
 INSERT INTO event(eid,rev,snap,kind,epoch,proof)
  SELECT id,s.rev,s.snap,'quality.changed',g.epoch,p FROM snapshot s CROSS JOIN gate g WHERE s.snap=x.snap;
 INSERT INTO quality_change VALUES(id,k,x.state,p);
END $$;
CREATE FUNCTION report_issue(e bigint,k ident,who ident,cmd ident,s ident,node_id ident,category text,p digest)
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE x finding;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 PERFORM demand(EXISTS(SELECT FROM snapshot WHERE snap=s AND state='sealed' AND path_ok(rev)),'denied');
 SELECT * INTO x FROM finding WHERE reporter=who AND command=cmd;
 IF FOUND THEN
   PERFORM demand((x.snap,x.root,x.kind,x.proof)=(s,node_id,category,p),'issue conflict');
   RETURN x.issue;
 END IF;
 -- Неизвестный корень или неполный граф переводит координатор в режим '*'.
 INSERT INTO finding VALUES(k,who,cmd,s,node_id,category,p,'open',NULL,NULL);
 WITH RECURSIVE reach(n) AS (
  SELECT node_id::text COLLATE "C" UNION
  SELECT d.result::text COLLATE "C" FROM influence d JOIN reach z ON z.n=d.basis WHERE d.snap=s)
 INSERT INTO affected_node SELECT k,n FROM reach UNION
 SELECT k,'*' WHERE node_id='*' OR NOT EXISTS(SELECT FROM influence WHERE snap=s AND basis=node_id);
 UPDATE gate SET catalog_epoch=catalog_epoch+1;
 PERFORM quality_event(k,p);
 RETURN k;
END $$;
-- Закрывается ровно один дефект. Старый снимок остаётся помеченным при fixed.
CREATE FUNCTION resolve_issue(e bigint,k ident,final_state text,next_s ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x finding; r ident;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT * INTO STRICT x FROM finding WHERE issue=k FOR UPDATE;
 IF x.state IN ('fixed','dismissed') THEN
   PERFORM demand((x.state,x.replacement,x.resolution) IS NOT DISTINCT FROM
    (final_state,next_s,p),'resolution conflict'); RETURN;
 END IF;
 PERFORM demand(final_state IN ('fixed','dismissed','checking','blocked'),'bad transition');
 SELECT rev INTO STRICT r FROM snapshot WHERE snap=x.snap;
 IF x.kind IN ('reader','ocr') AND final_state='fixed' THEN
  PERFORM demand(next_s<>x.snap AND EXISTS(SELECT FROM snapshot s WHERE s.snap=next_s AND s.rev=r
   AND s.inventory='complete' AND s.state='sealed' AND NOT EXISTS
    (SELECT FROM part b WHERE b.snap=s.snap AND b.state='gap')),'unverified replacement');
  PERFORM demand(NOT EXISTS(SELECT FROM finding f WHERE f.snap IN (x.snap,next_s) AND f.issue<>k
       AND f.kind<>'consumer' AND f.state IN ('open','checking','blocked')),'other finding');
  IF EXISTS(SELECT FROM head WHERE rev=r AND snap=x.snap) THEN PERFORM promote(e,r,next_s,x.snap);
  ELSE PERFORM demand(EXISTS(SELECT FROM head WHERE rev=r AND snap=next_s),'historical replacement'); END IF;
 ELSE
  PERFORM demand(next_s IS NULL AND (final_state<>'fixed' OR x.kind IN ('consumer','analysis')),'requires reclassification');
 END IF;
 UPDATE finding SET state=final_state,replacement=next_s,
  resolution=CASE WHEN final_state IN ('fixed','dismissed') THEN p END WHERE issue=k;
 UPDATE gate SET catalog_epoch=catalog_epoch+1;
 PERFORM quality_event(k,p);
END $$;
-- Два одновременных дефекта одного источника нельзя закрывать по очереди сменой одного head.
CREATE FUNCTION resolve_layers(e bigint,s ident,ids ident[],next_s ident,p digest)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE r ident; k ident;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT rev INTO STRICT r FROM snapshot WHERE snap=s;
 PERFORM demand(cardinality(ids)>0 AND EXISTS(SELECT FROM finding WHERE issue=ANY(ids) AND kind IN ('reader','ocr')) AND cardinality(ids)=(SELECT count(*) FROM finding f
   WHERE f.snap=s AND f.kind IN ('reader','ocr','analysis') AND f.issue=ANY(ids)),'bad group');
 IF NOT EXISTS(SELECT FROM finding f WHERE f.issue=ANY(ids)
     AND (f.state,f.replacement,f.resolution) IS DISTINCT FROM ('fixed'::text,next_s,p)) THEN RETURN; END IF;
 PERFORM demand(next_s<>s AND EXISTS(SELECT FROM snapshot n WHERE n.snap=next_s AND n.rev=r
   AND n.inventory='complete' AND n.state='sealed' AND NOT EXISTS
    (SELECT FROM part b WHERE b.snap=n.snap AND b.state='gap')),'unverified replacement');
 PERFORM demand((SELECT count(*) FROM finding f WHERE f.issue=ANY(ids) AND f.state IN ('open','checking','blocked'))=cardinality(ids)
    AND NOT EXISTS(SELECT FROM finding f WHERE f.snap IN (s,next_s) AND NOT(f.issue=ANY(ids))
        AND f.kind<>'consumer' AND f.state IN ('open','checking','blocked')),'group changed');
 IF EXISTS(SELECT FROM head WHERE rev=r AND snap=s) THEN PERFORM promote(e,r,next_s,s);
 ELSE PERFORM demand(EXISTS(SELECT FROM head WHERE rev=r AND snap=next_s),'historical replacement'); END IF;
 UPDATE gate SET catalog_epoch=catalog_epoch+1;
 FOREACH k IN ARRAY ids LOOP
    UPDATE finding SET state='fixed',replacement=next_s,resolution=p WHERE issue=k;
    PERFORM quality_event(k,p);
 END LOOP;
END $$;
CREATE FUNCTION guard_promotion() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand(NOT EXISTS(SELECT FROM finding f WHERE f.snap=NEW.snap
     AND f.kind IN ('source','reader','ocr','unknown') AND f.state<>'dismissed'),'invalid destination');
 RETURN NEW;
END $$;
CREATE TRIGGER clean_head BEFORE INSERT OR UPDATE OF snap ON head FOR EACH ROW EXECUTE FUNCTION guard_promotion();
CREATE VIEW invalid_output AS
 SELECT f.snap,a.node,f.issue FROM finding f JOIN affected_node a USING(issue) WHERE f.state<>'dismissed';
-- Не допускать новый результат от признанного проблемным основания в том же слепке.
CREATE FUNCTION clean_basis() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM gate WHERE ready FOR SHARE;
 PERFORM demand(FOUND AND NOT EXISTS(SELECT FROM invalid_output i WHERE i.snap=NEW.snap
     AND i.node IN ('*',NEW.basis,NEW.result)),'tainted input');
 RETURN NEW;
END $$;
CREATE TRIGGER guard_edge BEFORE INSERT ON influence FOR EACH ROW EXECUTE FUNCTION clean_basis();
-- Запрет на старые выходы, включая fixed. Без доказанной карты запрещён весь слепок.
CREATE OR REPLACE FUNCTION readable(s ident,a ident DEFAULT NULL) RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT NOT EXISTS(SELECT FROM invalid_output i JOIN finding f USING(issue)
  WHERE i.snap=s AND (i.node='*' OR (a IS NULL AND (f.kind IN ('reader','ocr','source','unknown')
    OR EXISTS(SELECT FROM anchor z WHERE z.snap=s AND z.ref=i.node)))
  OR i.node=a OR i.node IN (SELECT z.ref FROM anchor z JOIN anchor u USING(snap,part,n)
      WHERE u.snap=s AND u.ref=a)))
$$;
GRANT SELECT,INSERT ON policy_version,release_vote,influence,quality_change,affected_node,original_hold,retirement,finding TO fs_coordinator;
GRANT UPDATE(withdrawn) ON release_vote TO fs_coordinator;
GRANT UPDATE(released) ON original_hold TO fs_coordinator;
GRANT UPDATE(completed) ON retirement TO fs_coordinator;
GRANT UPDATE(state,replacement,resolution) ON finding TO fs_coordinator;
GRANT SELECT ON invalid_output TO fs_coordinator;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA fs FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA fs TO fs_coordinator;
COMMIT;
