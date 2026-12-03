from __future__ import annotations

import os
from pathlib import Path

import firebase_admin
from dotenv import load_dotenv
from firebase_admin import credentials

BACKEND_DIR = Path(__file__).resolve().parents[2]
load_dotenv(dotenv_path=BACKEND_DIR / ".env")


def initialize_firebase(expected_project_id: str | None = None):
    try:
        app = firebase_admin.get_app()
    except ValueError:
        credential_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if credential_path:
            path = Path(credential_path)
            if not path.is_absolute():
                path = BACKEND_DIR / path
            if not path.is_file():
                raise RuntimeError("File GOOGLE_APPLICATION_CREDENTIALS tidak ditemukan.")
        else:
            default_path = BACKEND_DIR / "serviceAccountKey.json"
            path = default_path if default_path.is_file() else None

        credential = credentials.Certificate(str(path)) if path else None
        credential_project_id = getattr(credential, "project_id", None)
        if (
            expected_project_id
            and credential_project_id
            and credential_project_id != expected_project_id
        ):
            raise RuntimeError(
                f"Project pada Firebase credential tidak cocok: "
                f"{credential_project_id!r}."
            )

        options = {"projectId": expected_project_id} if expected_project_id else None
        app = firebase_admin.initialize_app(credential, options=options)

    project_id = app.project_id
    if not project_id:
        raise RuntimeError(
            "Firebase project ID tidak dapat dipastikan. Set FIREBASE_PROJECT_ID "
            "atau gunakan --firebase-project."
        )
    if expected_project_id and project_id != expected_project_id:
        raise RuntimeError(
            f"Firebase project tidak cocok: aktual {project_id!r}, "
            f"diminta {expected_project_id!r}."
        )
    return app, project_id
