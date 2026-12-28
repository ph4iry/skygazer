import logging
import os
import re
import threading
import time

import requests
from cachetools import TTLCache
from flask import Blueprint, request, jsonify
from flask_cors import cross_origin
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from haversine import haversine

# Geocoding comes from Geoapify when GEOAPIFY_KEY is set, otherwise from Photon. Photon's public
# instance refuses connections from some hosts (Render among them), so production uses Geoapify;
# PHOTON_URL can point at a self-hosted Photon instead.
GEOAPIFY_KEY = os.environ.get("GEOAPIFY_KEY")
GEOAPIFY_AUTOCOMPLETE_URL = "https://api.geoapify.com/v1/geocode/autocomplete"
GEOAPIFY_REVERSE_URL = "https://api.geoapify.com/v1/geocode/reverse"
GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
PHOTON_URL = os.environ.get("PHOTON_URL", "https://photon.komoot.io/api")
PHOTON_REVERSE_URL = os.environ.get("PHOTON_REVERSE_URL", re.sub(r"/api/?$", "/reverse", PHOTON_URL))
USER_AGENT = "skygazer/1.0 (+https://github.com/ph4iry/skygazer)"
TIMEOUT = 5          # seconds per geocoder request
MIN_QUERY_LENGTH = 3
MAX_RESULTS = 5
FETCH_LIMIT = 15     # ask for more than we return, since non-US results get filtered out
COUNTRY_CODE = "US"

# public places a viewing spot can snap to, as Photon OSM tags and as Geoapify categories
PLACE_TAGS = [
  "leisure:park", "leisure:nature_reserve",
  "boundary:national_park", "boundary:protected_area",
  "tourism:viewpoint", "tourism:camp_site", "tourism:picnic_site", "leisure:picnic_table",
]
GEOAPIFY_PLACE_CATEGORIES = [
  "leisure.park", "leisure.park.nature_reserve", "natural.protected_area",
  "tourism.attraction.viewpoint", "camping.camp_site", "leisure.picnic.picnic_site",
]
PLACE_RADIUS_KM = 15
PLACE_LIMIT = 25
GEOAPIFY_PLACE_LIMIT = 20  # Geoapify charges one credit per 20 places
# marine reserves are tagged like parks but are mostly water
WATER_PLACE = re.compile(r"\b(marine|underwater)\b", re.IGNORECASE)
# numbered campground pads and loops ("Site 7", "Campsite 12", "Loop B") aren't destinations
PLACEHOLDER_PLACE = re.compile(r"^((camp)?site|pad|loop|lot)\s*#?\s*[\w-]{1,4}$", re.IGNORECASE)

# warnings go to stderr, which hosts like Render show in their logs
logger = logging.getLogger(__name__)

geocode = Blueprint("geocode", __name__)
limiter = Limiter(key_func=get_remote_address, storage_uri="memory://")

cache = TTLCache(maxsize=10_000, ttl=24 * 60 * 60)
cache_lock = threading.Lock()

class Throttle:
  """Spaces out calls across the whole app to at most `rate` per second."""

  def __init__(self, rate, max_wait):
    self.interval = 1 / rate
    self.max_wait = max_wait
    self.next_slot = 0.0
    self.lock = threading.Lock()

  def acquire(self):
    with self.lock:
      now = time.monotonic()
      slot = max(now, self.next_slot)
      if slot - now > self.max_wait:
        return False
      self.next_slot = slot + self.interval
    time.sleep(slot - now)
    return True

# shared by every outbound geocoder call (Geoapify's free plan allows 5/s, Photon asks for less)
outbound_throttle = Throttle(rate=2, max_wait=1)

def geocoder():
  return "geoapify" if GEOAPIFY_KEY else "photon"

def redact(text):
  # error messages can contain the full request URL, which carries the Geoapify key
  return re.sub(r"(apiKey=)[^&\s'\"]+", r"\1REDACTED", str(text))

def normalize(query):
  return re.sub(r"\s+", " ", query).strip().lower()

def make_label(props):
  street = " ".join(p for p in (props.get("housenumber"), props.get("street")) if p)
  name = props.get("name")
  city = props.get("city") or props.get("locality") or props.get("district") or props.get("county")
  region = " ".join(p for p in (props.get("state"), props.get("postcode")) if p)

  parts = [name if name != street else None, street, city if city != name else None, region]
  return ", ".join(p for p in parts if p)

def make_locality(props):
  city = props.get("city") or props.get("locality") or props.get("district") or props.get("county")
  return ", ".join(p for p in (city, props.get("state")) if p)

def feature_coordinates(feature):
  props = feature.get("properties") or {}
  try:
    if props.get("lat") is not None and props.get("lon") is not None:
      return float(props["lat"]), float(props["lon"])
    # GeoJSON points are [lon, lat]
    lon, lat = feature["geometry"]["coordinates"][:2]
    return float(lat), float(lon)
  except (KeyError, TypeError, ValueError):
    return None

def country_code(props):
  # Photon calls it "countrycode" ("US"), Geoapify "country_code" ("us")
  return (props.get("countrycode") or props.get("country_code") or "").upper()

def parse_features(data):
  results = []
  seen = set()
  for feature in data.get("features", []):
    props = feature.get("properties", {})
    if country_code(props) != COUNTRY_CODE:
      continue
    coords = feature_coordinates(feature)
    if coords is None:
      continue
    lat, lon = coords

    label = make_label(props)
    if not label or label in seen:
      continue
    seen.add(label)
    results.append({"label": label, "lat": lat, "lon": lon})
    if len(results) == MAX_RESULTS:
      break
  return results

def geocoder_get(url, params):
  """Returns the geocoder's JSON, or None if it couldn't be reached (so callers don't cache it)."""
  name = "Geoapify" if url.startswith("https://api.geoapify.com") else "Photon"
  if not outbound_throttle.acquire():
    logger.warning("%s request skipped: outbound throttle is full", name)
    return None
  try:
    response = requests.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    if response.status_code != 200:
      logger.warning("%s returned HTTP %s for %s: %s", name, response.status_code, url, redact(response.text[:200]))
      return None
    return response.json()
  except (requests.RequestException, ValueError) as error:
    logger.warning("%s request to %s failed: %s", name, url, redact(repr(error)))
    return None

def search_addresses(query):
  if geocoder() == "geoapify":
    data = geocoder_get(GEOAPIFY_AUTOCOMPLETE_URL, {
      "text": query, "limit": FETCH_LIMIT, "lang": "en", "filter": "countrycode:us",
      "format": "geojson", "apiKey": GEOAPIFY_KEY,
    })
  else:
    data = geocoder_get(PHOTON_URL, {"q": query, "limit": FETCH_LIMIT, "lang": "en"})
  return None if data is None else parse_features(data)

def cached(key, fetch):
  """Looks up `key` in the cache, otherwise calls `fetch` and caches anything but None."""
  with cache_lock:
    value = cache.get(key)
  if value is None:
    value = fetch()
    if value is not None:
      with cache_lock:
        cache[key] = value
  return value

def nearby_places(lat, lon):
  if geocoder() == "geoapify":
    data = geocoder_get(GEOAPIFY_PLACES_URL, {
      "categories": ",".join(GEOAPIFY_PLACE_CATEGORIES),
      # Geoapify takes lon before lat
      "filter": f"circle:{lon},{lat},{PLACE_RADIUS_KM * 1000}",
      "bias": f"proximity:{lon},{lat}",
      "limit": GEOAPIFY_PLACE_LIMIT, "lang": "en", "apiKey": GEOAPIFY_KEY,
    })
  else:
    data = geocoder_get(PHOTON_REVERSE_URL, {
      "lat": lat, "lon": lon, "radius": PLACE_RADIUS_KM, "limit": PLACE_LIMIT, "lang": "en", "osm_tag": PLACE_TAGS,
    })
  if data is None:
    return None

  places = []
  for feature in data.get("features", []):
    props = feature.get("properties", {})
    coords = feature_coordinates(feature)
    name = (props.get("name") or "").strip()
    # skip unnamed places, marine reserves, and placeholder names like campsite "B" or "Site 7"
    if coords is None or len(name) < 3 or WATER_PLACE.search(name) or PLACEHOLDER_PLACE.match(name):
      continue
    places.append({
      "name": name,
      "label": make_locality(props),
      "type": props.get("osm_value") or next(iter(props.get("categories") or []), None),
      "lat": coords[0],
      "lon": coords[1],
    })
  return places

def nearby_locality(lat, lon):
  if geocoder() == "geoapify":
    data = geocoder_get(GEOAPIFY_REVERSE_URL, {
      "lat": lat, "lon": lon, "limit": 1, "lang": "en", "format": "geojson", "apiKey": GEOAPIFY_KEY,
    })
  else:
    data = geocoder_get(PHOTON_REVERSE_URL, {"lat": lat, "lon": lon, "limit": 1, "lang": "en"})
  if data is None:
    return None
  features = data.get("features", [])
  return make_locality(features[0].get("properties", {})) if features else ""

def find_public_place(lat, lon, origin, bortle_at, max_bortle, penalty_km):
  """
  Finds the best public place (park, reserve, viewpoint, campsite...) near the dark spot at
  (lat, lon). Places brighter than `max_bortle` (the spot's own class) are skipped so snapping
  never makes the sky worse; the rest are ranked by distance from `origin`, the user's
  location, plus `penalty_km(bortle)`, the same darkness penalty the pixel search uses.

  Returns a place dict, a {"name": None, "label": "near ..."} fallback when no place
  qualifies, or None if the geocoder couldn't be reached.
  """
  key = (round(lat, 4), round(lon, 4))
  places = cached(("places", *key), lambda: nearby_places(lat, lon))
  if places is None:
    return None

  scored = []
  for p in places:
    bortle = bortle_at(p["lat"], p["lon"])
    if 1 <= bortle <= max_bortle:
      scored.append((haversine(origin, (p["lat"], p["lon"])) + penalty_km(bortle), p))
  if scored:
    return min(scored, key=lambda item: item[0])[1]

  locality = cached(("locality", *key), lambda: nearby_locality(lat, lon))
  if not locality:
    return None
  return {"name": None, "label": f"near {locality}", "type": None, "lat": lat, "lon": lon}

@geocode.route("/autocomplete")
@cross_origin(expose_headers=["X-Geocoder"])
@limiter.limit("30 per minute")
def autocomplete():
  query = normalize(request.args.get("q", type=str, default=""))
  results = cached(query, lambda: search_addresses(query)) if len(query) >= MIN_QUERY_LENGTH else []

  response = jsonify(results or [])
  # the client shows the matching credit line ("Powered by Geoapify" or Photon)
  response.headers["X-Geocoder"] = geocoder()
  return response
