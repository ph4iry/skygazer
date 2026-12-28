import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import app as server  # noqa: E402
import geocode  # noqa: E402

KEY = "test-geoapify-key"
DARK_SPOT = (42.6875, -70.6292)
BOSTON = (42.36, -71.06)

def feature(lat, lon, **props):
  # Geoapify GeoJSON: lat/lon in the properties, plus a [lon, lat] point
  return {
    "type": "Feature",
    "properties": {"lat": lat, "lon": lon, **props},
    "geometry": {"type": "Point", "coordinates": [lon, lat]},
  }

ADDRESS = feature(
  42.35504, -71.066071,
  name="Boston Common", city="Boston", state="Massachusetts", postcode="02108", country_code="us",
)
CANADA = feature(43.65, -79.38, name="Toronto", state="Ontario", country_code="ca")
PARK = feature(42.6892, -70.6328, name="Halibut Point State Park", city="Rockport", state="Massachusetts",
               categories=["leisure.park", "natural.protected_area"])
CAMP_PAD = feature(42.68, -70.62, name="Site 7", city="Rockport", state="Massachusetts", categories=["camping.camp_site"])

class FakeResponse:
  def __init__(self, status_code=200, data=None, text=""):
    self.status_code = status_code
    self.data = data
    self.text = text

  def json(self):
    return self.data

@pytest.fixture
def geoapify(monkeypatch):
  """Turns on Geoapify and answers each endpoint separately, recording every call."""
  state = {
    "autocomplete": FakeResponse(data={"type": "FeatureCollection", "features": [CANADA, ADDRESS]}),
    "places": FakeResponse(data={"type": "FeatureCollection", "features": [CAMP_PAD, PARK]}),
    "reverse": FakeResponse(data={"type": "FeatureCollection", "features": [feature(*DARK_SPOT, city="Rockport", state="Massachusetts")]}),
    "calls": [],
  }

  def fake_get(url, params=None, **kwargs):
    state["calls"].append((url, params))
    endpoint = url.rsplit("/", 1)[-1]
    response = state[endpoint]
    if isinstance(response, Exception):
      raise response
    return response

  monkeypatch.setattr(geocode, "GEOAPIFY_KEY", KEY)
  monkeypatch.setattr(geocode.requests, "get", fake_get)
  monkeypatch.setattr(geocode, "outbound_throttle", geocode.Throttle(rate=1000, max_wait=1))
  geocode.cache.clear()
  geocode.limiter.reset()
  return state

@pytest.fixture
def client():
  return server.app.test_client()

def test_autocomplete_uses_geoapify_restricted_to_the_us(client, geoapify):
  response = client.get("/autocomplete", query_string={"q": "Boston Common"}, headers={"Origin": "http://localhost:3000"})

  assert response.get_json() == [{"label": "Boston Common, Boston, Massachusetts 02108", "lat": 42.35504, "lon": -71.066071}]
  [(url, params)] = geoapify["calls"]
  assert url == geocode.GEOAPIFY_AUTOCOMPLETE_URL
  assert params["text"] == "boston common"
  assert params["filter"] == "countrycode:us"
  assert params["format"] == "geojson"
  assert params["apiKey"] == KEY

def test_autocomplete_tells_the_client_which_geocoder_answered(client, geoapify):
  response = client.get("/autocomplete", query_string={"q": "Boston Common"}, headers={"Origin": "http://localhost:3000"})

  assert response.headers["X-Geocoder"] == "geoapify"
  # browsers can only read the header if it's exposed
  assert "X-Geocoder" in response.headers["Access-Control-Expose-Headers"]

def test_photon_is_used_without_a_key(client, geoapify, monkeypatch):
  monkeypatch.setattr(geocode, "GEOAPIFY_KEY", None)
  monkeypatch.setattr(geocode.requests, "get", lambda url, **kwargs: geoapify["calls"].append((url, kwargs)) or FakeResponse(data={"features": []}))

  response = client.get("/autocomplete", query_string={"q": "Boston Common"})

  assert response.headers["X-Geocoder"] == "photon"
  assert geoapify["calls"][0][0] == geocode.PHOTON_URL

def test_coordinates_come_from_the_properties_in_lat_lon_order(geoapify):
  geoapify["autocomplete"] = FakeResponse(data={"features": [feature(35.25, -120.5, name="Somewhere", state="California", country_code="us")]})

  [result] = geocode.search_addresses("somewhere")

  assert (result["lat"], result["lon"]) == (35.25, -120.5)

def test_places_search_a_circle_around_the_dark_spot(geoapify):
  place = geocode.find_public_place(*DARK_SPOT, origin=BOSTON, bortle_at=lambda lat, lon: 2, max_bortle=4, penalty_km=lambda b: 0)

  assert place["name"] == "Halibut Point State Park"
  assert place["label"] == "Rockport, Massachusetts"
  assert place["type"] == "leisure.park"
  url, params = geoapify["calls"][0]
  assert url == geocode.GEOAPIFY_PLACES_URL
  # Geoapify wants lon before lat
  assert params["filter"] == f"circle:{DARK_SPOT[1]},{DARK_SPOT[0]},15000"
  assert params["bias"] == f"proximity:{DARK_SPOT[1]},{DARK_SPOT[0]}"
  assert "leisure.park" in params["categories"].split(",")
  assert params["apiKey"] == KEY

def test_falls_back_to_a_reverse_geocoded_locality(geoapify):
  geoapify["places"] = FakeResponse(data={"features": []})

  place = geocode.find_public_place(*DARK_SPOT, origin=BOSTON, bortle_at=lambda lat, lon: 2, max_bortle=4, penalty_km=lambda b: 0)

  assert place["label"] == "near Rockport, Massachusetts"
  url, params = geoapify["calls"][1]
  assert url == geocode.GEOAPIFY_REVERSE_URL
  assert (params["lat"], params["lon"]) == DARK_SPOT

def test_the_api_key_never_reaches_the_logs(geoapify, caplog):
  geoapify["autocomplete"] = requests.ConnectionError(
    f"Max retries exceeded with url: /v1/geocode/autocomplete?text=boston&apiKey={KEY} (Connection refused)"
  )

  with caplog.at_level("WARNING", logger="geocode"):
    assert geocode.search_addresses("boston") is None

  assert "Geoapify request" in caplog.text
  assert "Connection refused" in caplog.text
  assert KEY not in caplog.text
  assert "apiKey=REDACTED" in caplog.text

def test_geoapify_errors_are_logged_without_the_key(geoapify, caplog):
  geoapify["autocomplete"] = FakeResponse(status_code=401, text=f'{{"error":"Unauthorized","message":"Invalid apiKey={KEY}"}}')

  with caplog.at_level("WARNING", logger="geocode"):
    assert geocode.search_addresses("boston") is None

  assert "Geoapify returned HTTP 401" in caplog.text
  assert KEY not in caplog.text
