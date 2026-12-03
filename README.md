# Backend file storage

Uploaded task/trip attachments, doctor certificates, profile photos, face-registration photos, and attendance selfies are stored under `APP_FILE_STORAGE_DIR`. PostgreSQL stores file URLs and metadata only. The default local directory is `backend/uploads`; it is excluded from Git.

## Deployment storage

Set `APP_FILE_STORAGE_DIR` to a persistent, writable directory before starting FastAPI. For Docker, mount a persistent volume at `/app/uploads`; the Docker image sets that path as its storage directory. Do not rely on the container's writable layer for files that must survive container replacement.

Example Docker mount:

```text
<persistent-host-directory>:/app/uploads
```

Back up this directory together with PostgreSQL. Restoring only the database will leave file URLs pointing to missing files.

The Compose file in this directory runs both PostgreSQL and FastAPI. Copy `.env.example` to `.env`, set unique credentials, and keep `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` consistent with `DATABASE_URL_DOCKER`. The Docker database URL must use the Compose service hostname `postgres`, not `localhost`. `DATABASE_URL` remains available for running backend scripts directly on the host. Provide `serviceAccountKey.json` securely on the server; it is mounted read-only and must not be committed or included in a source archive.

Validate the Compose configuration before starting services:

```powershell
docker compose --env-file .env.example config --quiet
```

The API listens on port `12046` in the container and is bound to `127.0.0.1:8000` on the host for a reverse proxy. The named PostgreSQL volume remains `pgdata`; retain the same Compose project name when upgrading so Compose reuses the existing database volume.

## Existing data migration

The backfill requires the attachment tables and legacy payload columns created by `002_prepare_binary_attachments.sql`. Make a fresh PostgreSQL backup and confirm the storage directory/volume is persistent before applying it.

From `backend` in PowerShell:

```powershell
python scripts\migration\backfill_filesystem.py --dry-run
python scripts\migration\backfill_filesystem.py --apply
```

The dry run does not write to PostgreSQL or the filesystem. Resolve every `files_missing` count before applying. The apply command copies existing BYTEA, base64, data URI, and supported Firebase Storage image/file URLs into the configured directory and replaces database payloads with URL metadata. It is safe to rerun after an interrupted run.

After apply, confirm `files_missing` and `remaining_payload_rows` are both zero, then remove the legacy columns:

```powershell
psql $env:DATABASE_URL -v ON_ERROR_STOP=1 -f migrations\003_filesystem_storage.sql
```

The SQL migration aborts if it finds binary or data URI payloads. Deploy the backend code and migration together; do not run migration `003` before the backfill has completed and the backup is verified.
