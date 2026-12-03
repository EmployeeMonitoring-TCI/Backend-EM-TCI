import json
import unittest

from scripts.migration.migrate_all import (
    DryRunCursor,
    BUSINESS_TRIP_ATTACHMENT_QUERY,
    _apply_conflict_policy,
    decode_attachment_payload,
    parse_bool,
    parse_date,
    parse_float_array,
    parse_timestamp,
    prepare_business_trip_receipts,
    prepare_task_attachments,
)


class MigrationDryRunTests(unittest.TestCase):
    def test_counts_new_existing_and_duplicate_source_ids(self):
        cursor = DryRunCursor({"users": {"existing-user"}})
        query = """
        INSERT INTO users (id, full_name) VALUES (%s, %s)
        ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name
        """

        cursor.execute(query, ("existing-user", "Existing"))
        cursor.execute(query, ("new-user", "New"))
        cursor.execute(query, ("new-user", "Duplicate"))

        self.assertEqual(
            cursor.counts["users"],
            {
                "source": 3,
                "would_insert": 1,
                "would_upsert": 1,
                "duplicate_source_id": 1,
            },
        )

    def test_rejects_non_insert_queries(self):
        cursor = DryRunCursor({"users": set()})

        with self.assertRaisesRegex(ValueError, "selain INSERT"):
            cursor.execute("DELETE FROM users WHERE id = %s", ("user-1",))

    def test_rejects_mismatched_parameter_count(self):
        cursor = DryRunCursor({"users": set()})

        with self.assertRaisesRegex(ValueError, "Jumlah parameter"):
            cursor.execute("INSERT INTO users (id) VALUES (%s)", ("user-1", "extra"))

    def test_apply_conflict_policies_are_explicit_and_distinct(self):
        query = """
        INSERT INTO users (id, full_name, phone) VALUES (%s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name;
        """

        insert_only = _apply_conflict_policy(query, "insert-only")
        firestore_wins = _apply_conflict_policy(query, "firestore-wins")

        self.assertIn("DO NOTHING", insert_only)
        self.assertNotIn("DO UPDATE SET", insert_only)
        self.assertIn("phone = EXCLUDED.phone", firestore_wins)

    def test_compares_existing_fields_without_exposing_values(self):
        cursor = DryRunCursor(
            {"users": {"user-1"}},
            lambda *args: {
                "id": args[2],
                "full_name": "Old Name",
                "phone": "111",
            },
        )
        query = """
        INSERT INTO users (id, full_name, phone) VALUES (%s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            full_name = EXCLUDED.full_name;
        """

        cursor.execute(query, ("user-1", "New Name", "222"))

        self.assertEqual(
            cursor.field_differences["users"],
            {"full_name": 1, "phone": 1},
        )
        self.assertEqual(cursor.conflict_update_columns["users"], {"full_name"})

    def test_compares_jsonb_without_parsing_nested_strings_as_json(self):
        cursor = DryRunCursor(
            {"users": {"user-1"}},
            lambda *args: {
                "id": args[2],
                "extra_data": {"uid": "user-123"},
            },
        )
        query = """
        INSERT INTO users (id, extra_data) VALUES (%s, %s)
        ON CONFLICT (id) DO UPDATE SET extra_data = EXCLUDED.extra_data;
        """

        cursor.execute(
            query,
            ("user-1", json.dumps({"uid": "user-123"})),
        )

        self.assertEqual(cursor.field_differences["users"], {})

    def test_strict_converters_reject_invalid_values(self):
        with self.assertRaisesRegex(ValueError, "Invalid timestamp"):
            parse_timestamp("not-a-timestamp")
        with self.assertRaisesRegex(ValueError, "Invalid date"):
            parse_date("not-a-date")
        with self.assertRaisesRegex(ValueError, "Invalid boolean"):
            parse_bool("sometimes")
        with self.assertRaisesRegex(ValueError, "Float arrays"):
            parse_float_array([None])

    def test_boolean_conversion_does_not_treat_false_string_as_true(self):
        self.assertFalse(parse_bool("false"))
        self.assertTrue(parse_bool("true"))

    def test_attachment_data_uri_decodes_to_bytes_and_mime_type(self):
        content, mime_type = decode_attachment_payload(
            "data:text/plain;base64,SGVsbG8="
        )

        self.assertEqual(content, b"Hello")
        self.assertEqual(mime_type, "text/plain")

    def test_task_attachments_are_removed_from_json_metadata(self):
        metadata, insert_values = prepare_task_attachments(
            "task-1",
            [
                {
                    "name": "note.txt",
                    "dataUri": "data:text/plain;base64,SGVsbG8=",
                    "size": 5,
                    "createdAt": "2026-12-01T10:00:00+00:00",
                }
            ],
        )

        self.assertNotIn("dataUri", metadata[0])
        self.assertEqual(metadata[0]["attachmentId"], insert_values[0][0])
        self.assertEqual(insert_values[0][5], "/api/task-attachments/" + metadata[0]["attachmentId"])
        self.assertEqual(insert_values[0][4], "text/plain")
        self.assertNotIn(b"Hello", insert_values[0])

    def test_inline_business_trip_receipts_are_staged_as_url_rows(self):
        metadata, insert_values = prepare_business_trip_receipts(
            "claim-1",
            "user-1",
            [
                {
                    "name": "receipt.txt",
                    "base64": "data:text/plain;base64,SGVsbG8=",
                }
            ],
        )

        self.assertNotIn("base64", metadata[0])
        self.assertEqual(metadata[0]["attachmentId"], insert_values[0][0])
        self.assertEqual(
            insert_values[0][5],
            "/api/business-trip/attachments/" + metadata[0]["attachmentId"],
        )
        self.assertEqual(BUSINESS_TRIP_ATTACHMENT_QUERY.count("%s"), len(insert_values[0]))
        self.assertNotIn(b"Hello", insert_values[0])


if __name__ == "__main__":
    unittest.main()
