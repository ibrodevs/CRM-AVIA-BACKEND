"""Duration of normalized supplier journeys, including connection time."""
from math import inf

from django.utils.dateparse import parse_datetime


def offer_duration_minutes(itinerary):
    if not isinstance(itinerary, dict):
        return inf
    segments = itinerary.get("segments") or [itinerary]
    if not isinstance(segments, list):
        return inf
    journeys = {}
    for segment in segments:
        if not isinstance(segment, dict):
            return inf
        try:
            departure = parse_datetime(segment.get("departure") or "")
            arrival = parse_datetime(segment.get("arrival") or "")
            if departure is None or arrival is None or arrival < departure:
                return inf
            key = str(segment.get("journey_index", 0))
            start, end = journeys.get(key, (departure, arrival))
            journeys[key] = (min(start, departure), max(end, arrival))
        except (ValueError, TypeError):
            return inf
    return sum((end - start).total_seconds() / 60 for start, end in journeys.values())
