"""
data/processors/classifier.py

Vehicle classification engine that determines what TYPE of vehicle
an aircraft observation represents (drone, helicopter, light aircraft,
commercial airplane, etc.) based on multiple signals.

The old approach used a single rule: "altitude <= 122m = drone."
That missed high-flying commercial drones and misclassified every
low-flying helicopter, ultralight, and paraglider as a drone.

This engine scores each observation across multiple dimensions:
  - Altitude (low = more likely drone)
  - Speed/velocity (slow = more likely drone)
  - Vertical rate (hovering = more likely drone/helicopter)
  - Callsign patterns (empty or short = more likely drone)
  - OpenSky aircraft category code (when available)

Each signal produces a score, and the engine picks the vehicle type
with the highest combined score. It also outputs a confidence level
(0.0 to 1.0) so the UI can show how certain the classification is.
"""

import logging
import re

logger = logging.getLogger(__name__)

# -- Vehicle type constants --
# These are the possible values for FlightRecord.vehicle_type
DRONE = "drone"
HELICOPTER = "helicopter"
LIGHT_AIRCRAFT = "light_aircraft"
COMMERCIAL_AIRCRAFT = "commercial_aircraft"
UNKNOWN = "unknown"

# -- OpenSky aircraft category codes --
# The OpenSky API can return a "category" field (index 17) that maps to
# these emitter categories defined by the ADS-B standard (DO-260B).
# Not all aircraft report this, so it may be None.
OPENSKY_CATEGORIES = {
    0: UNKNOWN,  # No info
    1: LIGHT_AIRCRAFT,  # Light (< 15500 lbs)
    2: LIGHT_AIRCRAFT,  # Small (15500 to 75000 lbs)
    3: COMMERCIAL_AIRCRAFT,  # Large (75000 to 300000 lbs)
    4: COMMERCIAL_AIRCRAFT,  # High Vortex Large
    5: COMMERCIAL_AIRCRAFT,  # Heavy (> 300000 lbs)
    6: COMMERCIAL_AIRCRAFT,  # High Performance (> 5g and > 400kts)
    7: HELICOPTER,  # Rotorcraft
    10: DRONE,  # Ultralight / UAV
    14: DRONE,  # UAV
    15: UNKNOWN,  # Space vehicle
    17: UNKNOWN,  # Surface vehicle
    18: UNKNOWN,  # Point obstacle
    19: UNKNOWN,  # Cluster obstacle
}

# -- Airline callsign prefixes --
# If a callsign starts with one of these ICAO airline codes, it is almost
# certainly a commercial airliner, regardless of altitude or speed.
AIRLINE_PREFIXES = {
    "AAL",
    "UAL",
    "DAL",
    "SWA",
    "ASA",
    "JBU",
    "NKS",
    "SKW",
    "RPA",
    "ENY",
    "PDT",
    "AWI",
    "FFT",
    "QXE",
    "FDX",
    "UPS",
    "GTI",
    "ABX",
    "ACA",
    "WJA",
    "CPA",
    "BAW",
    "DLH",
    "AFR",
    "KLM",
}

# -- Helicopter callsign patterns --
# These callsign patterns are commonly used by helicopter operators.
HELI_PATTERNS = [
    r"^N\d{1,4}[A-Z]{0,2}$",  # N-numbers common for heli operators
    r"^LIFE\d",  # Air ambulance (LifeFlight)
    r"^PHI\d",  # PHI helicopter company
    r"^ERA\d",  # Era helicopters
    r"^MED",  # Medical helicopters
    r"^RCMP",  # Law enforcement
    r"^USCG",  # Coast Guard
    r"^CBP",  # Border Patrol
]


def classify_aircraft(flight_data):
    """
    Takes a single flight dict (from the OpenSky fetcher) and returns
    a tuple of (vehicle_type, confidence, aircraft_category).

    The classification works like a voting system:
    1. Each signal "votes" for a vehicle type with a weight
    2. We tally the votes
    3. The type with the most votes wins
    4. Confidence = winner's votes / total votes

    Parameters:
        flight_data: dict with keys like icao24, callsign, altitude,
                     velocity, vertical_rate, category

    Returns:
        (vehicle_type: str, confidence: float, category_label: str)
    """
    # Collect weighted votes for each vehicle type
    votes = {
        DRONE: 0.0,
        HELICOPTER: 0.0,
        LIGHT_AIRCRAFT: 0.0,
        COMMERCIAL_AIRCRAFT: 0.0,
    }

    altitude = flight_data.get("altitude")
    velocity = flight_data.get("velocity")
    vertical_rate = flight_data.get("vertical_rate")
    callsign = flight_data.get("callsign", "").strip()
    category = flight_data.get("category")

    # --- Signal 1: OpenSky category (strongest signal when available) ---
    # This comes directly from the aircraft's ADS-B transponder and is the
    # most reliable classification signal. Weight: 5 points.
    category_label = None
    if category is not None and category in OPENSKY_CATEGORIES:
        mapped_type = OPENSKY_CATEGORIES[category]
        if mapped_type != UNKNOWN:
            votes[mapped_type] += 5.0
            category_label = mapped_type

    # --- Signal 2: Callsign analysis (strong signal) ---
    # Airlines use standardized 3-letter ICAO codes. If we see "UAL1234"
    # we know it's a United Airlines flight. Weight: 4 points.
    if callsign:
        prefix = callsign[:3].upper()
        if prefix in AIRLINE_PREFIXES:
            votes[COMMERCIAL_AIRCRAFT] += 4.0
            category_label = category_label or "airline"

        for pattern in HELI_PATTERNS:
            if re.match(pattern, callsign, re.IGNORECASE):
                votes[HELICOPTER] += 3.0
                category_label = category_label or "helicopter_callsign"
                break
    else:
        # Empty callsign is a moderate signal for drone -- many small
        # drones don't broadcast a callsign at all.
        votes[DRONE] += 2.0

    # --- Signal 3: Altitude (moderate signal) ---
    # FAA rules: recreational drones must stay below 400ft (122m).
    # Helicopters often fly 300-1500m. Airliners cruise at 9000-12000m.
    if altitude is not None:
        if altitude <= 122:
            votes[DRONE] += 3.0
            votes[HELICOPTER] += 1.0
        elif altitude <= 500:
            votes[DRONE] += 1.0
            votes[HELICOPTER] += 2.5
            votes[LIGHT_AIRCRAFT] += 1.5
        elif altitude <= 3000:
            votes[HELICOPTER] += 2.0
            votes[LIGHT_AIRCRAFT] += 2.5
        else:
            votes[COMMERCIAL_AIRCRAFT] += 3.0
            votes[LIGHT_AIRCRAFT] += 1.0

    # --- Signal 4: Velocity/speed (moderate signal) ---
    # Drones: typically 0-20 m/s (0-45 mph)
    # Helicopters: 20-80 m/s (45-180 mph)
    # Light aircraft: 30-80 m/s
    # Commercial aircraft: 80-260 m/s (180-580 mph)
    if velocity is not None:
        if velocity <= 20:
            votes[DRONE] += 2.5
            votes[HELICOPTER] += 1.5
        elif velocity <= 45:
            votes[HELICOPTER] += 2.0
            votes[LIGHT_AIRCRAFT] += 1.5
            votes[DRONE] += 0.5
        elif velocity <= 80:
            votes[LIGHT_AIRCRAFT] += 2.0
            votes[HELICOPTER] += 1.0
        else:
            votes[COMMERCIAL_AIRCRAFT] += 3.0

    # --- Signal 5: Vertical rate (weak signal) ---
    # Drones can hover perfectly still (vertical_rate = 0).
    # Helicopters can also hover but usually at higher altitudes.
    # Fixed-wing aircraft must keep moving forward.
    if vertical_rate is not None:
        if abs(vertical_rate) < 0.5:
            # Hovering or very slow climb/descent
            votes[DRONE] += 1.5
            votes[HELICOPTER] += 1.5
        elif abs(vertical_rate) > 10:
            # Rapid climb/descent -- more likely powered aircraft
            votes[COMMERCIAL_AIRCRAFT] += 1.0
            votes[LIGHT_AIRCRAFT] += 1.0

    # --- Tally the votes ---
    total_votes = sum(votes.values())
    if total_votes == 0:
        return UNKNOWN, 0.0, None

    winner = max(votes, key=votes.get)
    confidence = round(votes[winner] / total_votes, 2)

    return winner, confidence, category_label
