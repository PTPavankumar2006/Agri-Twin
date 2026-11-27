import unittest
from unittest.mock import patch

from app import app


class WeatherConfigurationTest(unittest.TestCase):
    def test_missing_openweather_key_returns_service_unavailable(self):
        client = app.test_client()

        with patch.dict("os.environ", {"OPENWEATHER_API_KEY": ""}):
            with patch("app.API_KEY", None):
                response = client.get("/api/weather?lat=9.571529&lon=77.675734")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "OpenWeather API key is not configured",
        )


if __name__ == "__main__":
    unittest.main()
