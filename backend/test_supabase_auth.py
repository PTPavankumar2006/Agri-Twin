import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import app
import database.db as db


class SupabaseAuthRouteTests(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()
        self.config_patcher = patch.multiple(
            "app",
            SUPABASE_AUTH_ENABLED=True,
            SUPABASE_URL="https://example.supabase.co",
            SUPABASE_ANON_KEY="test-anon-key",
        )
        self.config_patcher.start()

    def tearDown(self):
        self.config_patcher.stop()

    @staticmethod
    def response(data, status=200):
        result = Mock()
        result.ok = status < 400
        result.status_code = status
        result.json.return_value = data
        return result

    @patch("app.requests.post")
    def test_registration_creates_local_session_when_email_confirmation_is_off(
        self, post
    ):
        post.return_value = self.response({
            "user": {
                "id": "supabase-user-id",
                "email": "farmer@example.com",
                "email_confirmed_at": "2026-01-01T00:00:00Z",
                "user_metadata": {"name": "Farmer", "mobile": "9988776655"},
            },
            "access_token": "access-token",
        })
        # The route calls its helper; replace the profile sync at that boundary.
        with patch("app.db.sync_supabase_farmer", return_value={
            "success": True,
            "farmer": {
                "id": 42,
                "name": "Farmer",
                "email": "farmer@example.com",
                "mobile": "9988776655",
            },
        }):
            response = self.client.post("/api/auth/register", json={
                "name": "Farmer",
                "mobile": "9988776655",
                "email": "farmer@example.com",
                "password": "Password@123",
            })

        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.get_json()["requires_email_confirmation"])
        post.assert_called_once()
        self.assertEqual(
            post.call_args.args[0],
            "https://example.supabase.co/auth/v1/signup",
        )
        self.assertEqual(post.call_args.kwargs["headers"]["apikey"], "test-anon-key")
        with self.client.session_transaction() as session:
            self.assertEqual(session["farmer_id"], 42)

    @patch("app.db.sync_supabase_farmer")
    @patch("app.requests.post")
    def test_registration_confirmation_does_not_create_app_session(self, post, sync_farmer):
        post.return_value = self.response({
            "user": {
                "id": "supabase-user-id",
                "email": "farmer@example.com",
                "user_metadata": {"name": "Farmer", "mobile": "9988776655"},
            },
            "access_token": None,
        })
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.get_json()["requires_email_confirmation"])
        sync_farmer.assert_not_called()
        with self.client.session_transaction() as session:
            self.assertNotIn("farmer_id", session)

    @patch("app.requests.post")
    def test_registration_accepts_direct_supabase_user_response(self, post):
        post.return_value = self.response({
            "id": "supabase-user-id",
            "email": "farmer@example.com",
            "user_metadata": {"name": "Farmer", "mobile": "9988776655"},
        })
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.get_json()["requires_email_confirmation"])
        self.assertIsNone(response.get_json()["farmer"])

    @patch("app.db.get_farm_by_farmer_id", return_value=None)
    @patch("app.db.sync_supabase_farmer", return_value={
        "success": True,
        "farmer": {
            "id": 42,
            "name": "Farmer",
            "email": "farmer@example.com",
            "mobile": "9988776655",
        },
    })
    @patch("app.requests.post")
    def test_login_uses_supabase_password_grant(self, post, sync_farmer, get_farm):
        post.return_value = self.response({
            "user": {
                "id": "supabase-user-id",
                "email": "farmer@example.com",
                "email_confirmed_at": "2026-01-01T00:00:00Z",
                "user_metadata": {},
            },
            "access_token": "access-token",
        })
        response = self.client.post("/api/auth/login", json={
            "identifier": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            post.call_args.args[0],
            "https://example.supabase.co/auth/v1/token?grant_type=password",
        )
        self.assertEqual(post.call_args.kwargs["json"]["email"], "farmer@example.com")
        sync_farmer.assert_called_once()
        get_farm.assert_called_once_with(42)
        with self.client.session_transaction() as session:
            self.assertEqual(session["farmer_id"], 42)

    def test_supabase_login_requires_email(self):
        response = self.client.post("/api/auth/login", json={
            "identifier": "9988776655",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("email address", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_when_supabase_email_provider_is_disabled(self, post):
        post.return_value = self.response({
            "code": "email_provider_disabled",
            "msg": "E.C.P is not enabled",
        }, status=400)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("Enable the Email provider", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_when_supabase_api_key_is_invalid(self, post):
        post.return_value = self.response({"message": "Invalid API key"}, status=401)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("same project as SUPABASE_URL", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_default_smtp_address_restriction(self, post):
        post.return_value = self.response({
            "code": "email_address_not_authorized",
            "msg": "Email address not authorized",
        }, status=400)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("Configure custom SMTP", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_confirmation_email_delivery_error(self, post):
        post.return_value = self.response({
            "msg": "Error sending confirmation email",
        }, status=400)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("domain verified", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_supabase_email_rate_limit(self, post):
        post.return_value = self.response({
            "code": "over_email_send_rate_limit",
            "msg": "Email rate limit exceeded",
        }, status=429)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("currently 2 emails per hour", response.get_json()["error"])
        self.assertIn("Authentication > Rate Limits", response.get_json()["error"])

    @patch("app.requests.post")
    def test_registration_explains_disabled_email_confirmation_delivery(self, post):
        post.return_value = self.response({
            "msg": "E.C.P is not enabled, returning",
        }, status=400)
        response = self.client.post("/api/auth/register", json={
            "name": "Farmer",
            "mobile": "9988776655",
            "email": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("Configure custom SMTP", response.get_json()["error"])

    @patch("app.db.sync_supabase_farmer")
    @patch("app.requests.post")
    def test_login_does_not_link_an_unconfirmed_email(self, post, sync_farmer):
        post.return_value = self.response({
            "user": {
                "id": "supabase-user-id",
                "email": "farmer@example.com",
                "user_metadata": {"name": "Farmer", "mobile": "9988776655"},
            },
            "access_token": "access-token",
        })
        response = self.client.post("/api/auth/login", json={
            "identifier": "farmer@example.com",
            "password": "Password@123",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn("Confirm your Supabase email", response.get_json()["error"])
        sync_farmer.assert_not_called()


class SupabaseFarmerSyncTests(unittest.TestCase):
    def test_identity_sync_creates_one_local_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "farmers.db"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("""
                    CREATE TABLE farmers (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        email TEXT UNIQUE,
                        mobile TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        supabase_user_id TEXT UNIQUE
                    )
                """)
            finally:
                connection.close()

            with patch("database.db.DB_PATH", database_path):
                first = db.sync_supabase_farmer(
                    "supabase-user-id",
                    "Farmer",
                    "farmer@example.com",
                    "9988776655",
                )
                repeated = db.sync_supabase_farmer(
                    "supabase-user-id",
                    "Updated Name",
                    "farmer@example.com",
                    "9988776655",
                )

                connection = db.get_db_connection()
                try:
                    profiles = connection.execute("SELECT id FROM farmers").fetchall()
                finally:
                    connection.close()

            self.assertTrue(first["success"])
            self.assertTrue(repeated["success"])
            self.assertEqual(first["farmer"]["id"], repeated["farmer"]["id"])
            self.assertEqual(len(profiles), 1)


if __name__ == "__main__":
    unittest.main()
