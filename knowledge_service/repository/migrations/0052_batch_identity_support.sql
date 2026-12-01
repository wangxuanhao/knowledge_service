CREATE FUNCTION refresh_identity_support_batch(selected_project text, selected_assertions text[])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    -- Serialize projection rebuilds against changes to the assertion authority.
    -- A non-key lock also permits FK checks from other statements to finish.
    PERFORM 1 FROM assertions
    WHERE project_id=selected_project AND id=ANY(selected_assertions)
    ORDER BY id FOR NO KEY UPDATE;

    DELETE FROM source_context_support
    WHERE project_id=selected_project AND assertion_id=ANY(selected_assertions);

    INSERT INTO source_context_support
    SELECT a.project_id,e.id,a.id,e.canonical_record_id,m.record_version_id,e.decision_version,a.kind,
           a.document_id,a.document_version_id,greatest(e.created_at,m.created_at,r.recorded_at),
           CASE WHEN e.next_at IS NOT NULL THEN greatest(e.next_at,e.created_at,m.created_at,r.recorded_at) END,
           a.payload::jsonb->>'valid_from',a.payload::jsonb->>'valid_until',
           a.payload::jsonb->>'valid_from' IS NOT NULL,a.payload::jsonb->>'valid_until' IS NOT NULL,
           coalesce(identity_support_epoch(a.payload::jsonb->>'valid_from'),0),
           coalesce(identity_support_epoch(a.payload::jsonb->>'valid_until'),0),
           coalesce(app.value#>>'{platforms,mode}','unknown'),identity_support_values(app.value->'platforms',true),
           coalesce(app.value#>>'{businesses,mode}','unknown'),identity_support_values(app.value->'businesses'),
           coalesce(app.value#>>'{audiences,mode}','unknown'),identity_support_values(app.value->'audiences'),
           coalesce(app.value,'{}'::jsonb),
           CASE WHEN e.next_at IS NOT NULL AND greatest(e.created_at,m.created_at,r.recorded_at)>=e.next_at
                THEN 'mapping_not_known_during_accepted_interval'
                WHEN identity_support_epoch(a.payload::jsonb->>'valid_from') IS NULL
                     OR identity_support_epoch(a.payload::jsonb->>'valid_until') IS NULL
                THEN 'invalid_source_time'
                WHEN a.payload::jsonb->>'valid_until' IS NOT NULL
                     AND a.payload::jsonb->>'valid_from' IS NOT NULL
                     AND identity_support_epoch(a.payload::jsonb->>'valid_until')<=identity_support_epoch(a.payload::jsonb->>'valid_from')
                THEN 'invalid_source_interval'
                WHEN EXISTS (SELECT 1 FROM jsonb_each(CASE WHEN jsonb_typeof(app.value)='object'
                      THEN app.value ELSE '{}'::jsonb END) d WHERE d.key NOT IN ('platforms','businesses','audiences')
                      OR (d.value<>'null'::jsonb AND (jsonb_typeof(d.value)<>'object'
                        OR coalesce(d.value->>'mode','') NOT IN ('unknown','all','specific')
                        OR (d.value->>'mode'='specific' AND cardinality(identity_support_values(d.value))=0)
                        OR (d.value->>'mode' IN ('all','unknown') AND cardinality(identity_support_values(d.value))>0))))
                     OR (app.value IS NOT NULL AND jsonb_typeof(app.value)<>'object')
                THEN 'invalid_source_applicability' END
    FROM assertions a JOIN (
      SELECT *,lead(created_at) OVER(PARTITION BY assertion_id ORDER BY decision_version,seq) next_at
      FROM assertion_events WHERE project_id=selected_project AND assertion_id=ANY(selected_assertions)
    ) e ON e.project_id=a.project_id AND e.assertion_id=a.id
    JOIN record_version_assertions m ON m.project_id=e.project_id AND m.assertion_event_id=e.id
      AND m.assertion_id=e.assertion_id AND m.record_id=e.canonical_record_id
    JOIN record_versions r ON r.project_id=m.project_id AND r.version_id=m.record_version_id
    CROSS JOIN LATERAL (SELECT nullif(a.payload::jsonb#>'{metadata,applicability}','null'::jsonb) value) app
    WHERE a.project_id=selected_project AND a.id=ANY(selected_assertions)
      AND e.to_status='accepted' AND a.kind IN ('entity','relation','attribute')
    ORDER BY e.id,r.version,m.record_version_id
    ON CONFLICT(project_id,id) DO NOTHING;
END;
$$;

CREATE OR REPLACE FUNCTION refresh_identity_support(selected_project text, selected_assertion text)
RETURNS void LANGUAGE sql AS $$
    SELECT refresh_identity_support_batch(selected_project, ARRAY[selected_assertion]);
$$;

DROP TRIGGER identity_support_event ON assertion_events;
DROP TRIGGER identity_support_mapping ON record_version_assertions;

CREATE OR REPLACE FUNCTION identity_support_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    batch record;
BEGIN
    FOR batch IN
        SELECT project_id,array_agg(DISTINCT assertion_id ORDER BY assertion_id) AS assertion_ids
        FROM inserted_support GROUP BY project_id ORDER BY project_id
    LOOP
        PERFORM refresh_identity_support_batch(batch.project_id, batch.assertion_ids);
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER identity_support_event AFTER INSERT ON assertion_events
    REFERENCING NEW TABLE AS inserted_support FOR EACH STATEMENT
    EXECUTE FUNCTION identity_support_changed();

CREATE TRIGGER identity_support_mapping AFTER INSERT ON record_version_assertions
    REFERENCING NEW TABLE AS inserted_support FOR EACH STATEMENT
    EXECUTE FUNCTION identity_support_changed();
