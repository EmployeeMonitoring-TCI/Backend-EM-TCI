BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.task_attachments
        WHERE content IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'task_attachments still contains binary payloads; run the filesystem backfill first';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.business_trip_attachments
        WHERE content IS NOT NULL OR base64 IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'business_trip_attachments still contains binary/base64 payloads; run the filesystem backfill first';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.tasks
        WHERE lower(COALESCE(attachments::TEXT, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.business_trips
        WHERE lower(COALESCE(receipts::TEXT, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.leave_requests
        WHERE lower(COALESCE(doctor_certificate, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.users
        WHERE lower(COALESCE(extra_data::TEXT, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.attendances
        WHERE lower(COALESCE(extra_data::TEXT, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.task_attachments
        WHERE lower(COALESCE(extra_data::TEXT, '')) LIKE '%data:%'
    ) OR EXISTS (
        SELECT 1 FROM public.business_trip_attachments
        WHERE lower(COALESCE(extra_data::TEXT, '')) LIKE '%data:%'
    ) THEN
        RAISE EXCEPTION 'data URI payloads remain in file metadata; run and verify the filesystem backfill first';
    END IF;
END
$$;

ALTER TABLE public.task_attachments
    DROP COLUMN IF EXISTS content;

ALTER TABLE public.business_trip_attachments
    DROP COLUMN IF EXISTS content,
    DROP COLUMN IF EXISTS base64;

COMMIT;
