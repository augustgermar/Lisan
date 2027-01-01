-- Legacy recurring slots that may follow, or themselves be, an unknown-effect failure. READ ONLY.
-- Run against a COPY (sqlite3 <DB> ".backup copy.sqlite") with all workers stopped.
-- Lists every queued or retry_wait recurring slot of an unsafe job type with TWO separate facts:
--   1. the slot's OWN history: attempts, max_attempts, its own error (first 80 chars), and
--      own_review = 'REVIEW OWN FAILURE' when the slot is retry_wait, has attempts > 0 or carries an
--      error. Such a slot is a failed occurrence that the worker will run AGAIN on restart
--      (retry_wait is promoted to queued when due), so its effect may already have happened.
--   2. how the most recent earlier occurrence of the same series (same type, rule and payload
--      apart from "due") ended. A clean prior says nothing about the slot's own failure.
SELECT CASE WHEN j.status = 'retry_wait' OR j.attempts > 0 OR COALESCE(j.error, '') <> ''
            THEN 'REVIEW OWN FAILURE' ELSE 'own ok' END AS own_review,
       j.id AS slot, j.job_type, j.status, j.attempts, j.max_attempts, j.scheduled_for, j.recurrence,
       COALESCE(substr(j.error, 1, 80), '') AS own_error,
       (SELECT p.id || ' | ' || p.status || ' | ' || COALESCE(substr(p.error, 1, 80), '')
          FROM jobs p
         WHERE p.id <> j.id AND p.job_type = j.job_type AND p.recurrence = j.recurrence
           AND json_remove(p.payload_json, '$.due') = json_remove(j.payload_json, '$.due')
           AND p.created_at <= j.created_at
         ORDER BY p.created_at DESC LIMIT 1) AS prior_occurrence
  FROM jobs j
 WHERE j.status IN ('queued', 'retry_wait') AND j.recurrence IS NOT NULL
   AND j.job_type IN ('task.reminder', 'agent.delegate', 'task.run_codex', 'task.prompt', 'plan.run', 'adjutant.cycle',
                      'self_repair.propose', 'self_repair.apply', 'self_repair.restart')
 ORDER BY (own_review = 'own ok'), j.scheduled_for;
