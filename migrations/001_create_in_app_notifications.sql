CREATE TABLE IF NOT EXISTS in_app_notifications (
    id UUID PRIMARY KEY,
    recipient_uid TEXT NOT NULL,
    recipient_email TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    category TEXT NOT NULL,
    data JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_read BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_in_app_notifications_recipient_created
    ON in_app_notifications (recipient_uid, created_at DESC);
