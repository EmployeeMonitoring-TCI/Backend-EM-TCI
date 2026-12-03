-- Back up the database before applying this one-time data conversion.
BEGIN;

ALTER TABLE public.business_trip_attachments
    ADD COLUMN IF NOT EXISTS content BYTEA,
    ADD COLUMN IF NOT EXISTS url TEXT;

CREATE TABLE IF NOT EXISTS public.task_attachments (
    id VARCHAR(128) PRIMARY KEY,
    task_id VARCHAR(128) NOT NULL,
    sort_order INTEGER NOT NULL,
    name VARCHAR(255),
    mime_type VARCHAR(100),
    content BYTEA,
    url TEXT,
    size_bytes INTEGER,
    added_by VARCHAR(255),
    created_at TIMESTAMPTZ,
    extra_data JSONB,
    CONSTRAINT uq_task_attachments_task_order UNIQUE (task_id, sort_order)
);

UPDATE public.business_trip_attachments
SET content = decode(
        regexp_replace(base64, '^data:[^,]*;base64,', ''),
        'base64'
    ),
    base64 = NULL
WHERE content IS NULL
  AND base64 IS NOT NULL
  AND base64 <> '';

WITH raw_attachments AS (
    SELECT
        task.id AS task_id,
        (item.ordinality - 1)::INTEGER AS sort_order,
        item.value AS metadata,
        COALESCE(
            NULLIF(item.value ->> 'dataUri', ''),
            NULLIF(item.value ->> 'base64', '')
        ) AS payload
    FROM public.tasks AS task
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE
            WHEN jsonb_typeof(task.attachments) = 'array' THEN task.attachments
            ELSE '[]'::JSONB
        END
    ) WITH ORDINALITY AS item(value, ordinality)
    WHERE item.value ? 'dataUri'
       OR item.value ? 'base64'
       OR item.value ? 'url'
),
normalized_attachments AS (
    SELECT
        COALESCE(
            NULLIF(metadata ->> 'attachmentId', ''),
            md5(task_id || ':' || sort_order::TEXT)
        ) AS id,
        task_id,
        sort_order,
        NULLIF(metadata ->> 'name', '') AS name,
        COALESCE(
            NULLIF(metadata ->> 'mimeType', ''),
            substring(payload FROM '^data:([^;,]+);base64,')
        ) AS mime_type,
        CASE
            WHEN payload ~ '^data:[^,]*;base64,' THEN
                decode(regexp_replace(payload, '^data:[^,]*;base64,', ''), 'base64')
            WHEN payload IS NOT NULL THEN decode(payload, 'base64')
            ELSE NULL
        END AS content,
        NULLIF(metadata ->> 'url', '') AS url,
        CASE
            WHEN COALESCE(metadata ->> 'size', '') ~ '^[0-9]+$'
                THEN (metadata ->> 'size')::INTEGER
            ELSE NULL
        END AS size_bytes,
        NULLIF(metadata ->> 'addedBy', '') AS added_by,
        CASE
            WHEN COALESCE(metadata ->> 'createdAt', '') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                THEN (metadata ->> 'createdAt')::TIMESTAMPTZ
            ELSE NULL
        END AS created_at,
        metadata - 'dataUri' - 'base64' - 'attachmentId' AS extra_data
    FROM raw_attachments
)
INSERT INTO public.task_attachments (
    id, task_id, sort_order, name, mime_type, content, url,
    size_bytes, added_by, created_at, extra_data
)
SELECT
    id, task_id, sort_order, name, mime_type, content, url,
    size_bytes, added_by, created_at, extra_data
FROM normalized_attachments
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    mime_type = EXCLUDED.mime_type,
    content = EXCLUDED.content,
    url = EXCLUDED.url,
    size_bytes = EXCLUDED.size_bytes,
    added_by = EXCLUDED.added_by,
    created_at = EXCLUDED.created_at,
    extra_data = EXCLUDED.extra_data;

UPDATE public.tasks AS task
SET attachments = (
    SELECT COALESCE(
        jsonb_agg(
            CASE
                WHEN item.value ? 'dataUri' OR item.value ? 'base64' OR item.value ? 'url'
                    THEN (item.value - 'dataUri' - 'base64')
                         || jsonb_build_object(
                             'attachmentId',
                             COALESCE(
                                 NULLIF(item.value ->> 'attachmentId', ''),
                                 md5(task.id || ':' || (item.ordinality - 1)::TEXT)
                             )
                         )
                ELSE item.value
            END
            ORDER BY item.ordinality
        ),
        '[]'::JSONB
    )
    FROM jsonb_array_elements(task.attachments)
        WITH ORDINALITY AS item(value, ordinality)
)
WHERE jsonb_typeof(task.attachments) = 'array'
  AND EXISTS (
      SELECT 1
      FROM jsonb_array_elements(task.attachments) AS item(value)
      WHERE item.value ? 'dataUri'
         OR item.value ? 'base64'
         OR item.value ? 'url'
  );

WITH raw_receipts AS (
    SELECT
        trip.id AS claim_id,
        trip.user_id,
        (item.ordinality - 1)::INTEGER AS sort_order,
        item.value AS metadata,
        COALESCE(
            NULLIF(item.value ->> 'base64', ''),
            NULLIF(item.value ->> 'dataUri', '')
        ) AS payload
    FROM public.business_trips AS trip
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE
            WHEN jsonb_typeof(trip.receipts) = 'array' THEN trip.receipts
            ELSE '[]'::JSONB
        END
    ) WITH ORDINALITY AS item(value, ordinality)
    WHERE item.value ? 'base64'
       OR item.value ? 'dataUri'
       OR item.value ? 'url'
),
normalized_receipts AS (
    SELECT
        COALESCE(
            NULLIF(metadata ->> 'attachmentId', ''),
            md5('trip-inline:' || claim_id || ':' || sort_order::TEXT)
        ) AS id,
        claim_id,
        user_id,
        NULLIF(metadata ->> 'name', '') AS name,
        COALESCE(
            NULLIF(metadata ->> 'mimeType', ''),
            substring(payload FROM '^data:([^;,]+);base64,')
        ) AS mime_type,
        CASE
            WHEN payload ~ '^data:[^,]*;base64,' THEN
                decode(regexp_replace(payload, '^data:[^,]*;base64,', ''), 'base64')
            WHEN payload IS NOT NULL THEN decode(payload, 'base64')
            ELSE NULL
        END AS content,
        NULLIF(metadata ->> 'url', '') AS url,
        metadata - 'base64' - 'dataUri' - 'attachmentId' AS extra_data
    FROM raw_receipts
)
INSERT INTO public.business_trip_attachments (
    id, claim_id, user_id, name, mime_type, content, url, base64, extra_data
)
SELECT
    id, claim_id, user_id, name, mime_type, content, url, NULL, extra_data
FROM normalized_receipts
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    mime_type = EXCLUDED.mime_type,
    content = EXCLUDED.content,
    url = EXCLUDED.url,
    base64 = NULL,
    extra_data = EXCLUDED.extra_data;

UPDATE public.business_trips AS trip
SET receipts = (
    SELECT COALESCE(
        jsonb_agg(
            CASE
                WHEN item.value ? 'base64' OR item.value ? 'dataUri' OR item.value ? 'url'
                    THEN (item.value - 'base64' - 'dataUri')
                         || jsonb_build_object(
                             'attachmentId',
                             COALESCE(
                                 NULLIF(item.value ->> 'attachmentId', ''),
                                 md5('trip-inline:' || trip.id || ':' || (item.ordinality - 1)::TEXT)
                             )
                         )
                ELSE item.value
            END
            ORDER BY item.ordinality
        ),
        '[]'::JSONB
    )
    FROM jsonb_array_elements(trip.receipts)
        WITH ORDINALITY AS item(value, ordinality)
)
WHERE jsonb_typeof(trip.receipts) = 'array'
  AND EXISTS (
      SELECT 1
      FROM jsonb_array_elements(trip.receipts) AS item(value)
      WHERE item.value ? 'base64'
         OR item.value ? 'dataUri'
         OR item.value ? 'url'
  );

COMMIT;
