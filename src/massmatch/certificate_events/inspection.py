"""Fold repeated inspection readings into the error upper bound.

Inspection readings are noisy and arrive in batches:

* one deviating reading must not churn the shortlist, so the aggregate takes a
  weighted median of the per-reading error magnitudes; a lone outlier is
  outvoted, while several agreeing readings move the centre;
* waiting for a recheck could let a drifting weight through, so corroborated
  readings do lift the bound rather than being discarded;
* the lift is graded by corroboration and by freshness: a reading ages out of
  its validity window, so its effect on the tolerance margin and on the
  rendered ranking shrinks as the evidence expires;
* readings only speak for the revision they were taken against and are void
  once the certificate is re-issued or the weight is deactivated.
"""

from dataclasses import dataclass
from decimal import Decimal

from .contracts import (
    READING_MEASURES,
    READING_EXPIRIES,
    READING_WINDOW,
    READING_UNCERTAINTIES,
)


CORROBORATION = 1.0


@dataclass(frozen=True)
class InspectionEvidence:
    certified_mg: Decimal
    upper_mg: Decimal
    penalty_mg: Decimal
    confidence: float
    readings: int
    decisive_at: int | None

    def details(self):
        return {
            'inspection_penalty_mg': str(self.penalty_mg),
            'inspection_upper_mg': str(self.upper_mg),
            'inspection_confidence': round(self.confidence, 6),
            'inspection_readings': self.readings,
        }


def _reading_error(reading):
    explicit = None
    for name in READING_MEASURES:
        if name in reading:
            explicit = reading[name]
            break
    if explicit is None:
        return None
    magnitude = abs(Decimal(str(explicit)))
    for name in READING_UNCERTAINTIES:
        if name in reading:
            magnitude += abs(Decimal(str(reading[name])))
            break
    return magnitude


def _reading_expiry(reading, observed):
    for name in READING_EXPIRIES:
        value = reading.get(name)
        if type(value) is int:
            return value
    return observed + READING_WINDOW


def usable_readings(signal, at):
    """Readings that still prove something about the served certificate."""
    if signal is None or signal.blocked:
        return []
    deactivated = signal.service_changed_at
    found = []
    for reading in signal.readings:
        observed = reading.get('observed_at')
        if type(observed) is not int or at < observed:
            continue
        if deactivated is not None and observed <= deactivated:
            continue
        expires = _reading_expiry(reading, observed)
        if at >= expires:
            continue
        span = expires - observed
        if span <= 0:
            continue
        magnitude = _reading_error(reading)
        if magnitude is None:
            continue
        weight = (expires - at) / span
        found.append((magnitude, weight, observed))
    return found


def _weighted_median(ordered):
    total = sum(weight for _, weight, _ in ordered)
    running = 0.0
    for item in ordered:
        running += item[1]
        if running >= total / 2:
            return item
    return ordered[-1]


def _confidence(ordered):
    """Effective number of agreeing readings times remaining freshness."""
    first = sum(weight for _, weight, _ in ordered)
    second = sum(weight * weight for _, weight, _ in ordered)
    effective = first * first / second if second else 0.0
    corroborated = effective / (effective + CORROBORATION) if effective else 0.0
    freshness = second / first if first else 0.0
    return corroborated * freshness


def inspection_evidence(signal, certified_error, at):
    certified = Decimal(str(certified_error))
    candidates = usable_readings(signal, at)
    if not candidates:
        return InspectionEvidence(certified, certified, Decimal(0), 0.0, 0, None)
    ordered = sorted(candidates, key=lambda item: (item[0], -item[1], -item[2]))
    magnitude, _, observed = _weighted_median(ordered)
    confidence = min(1.0, max(0.0, _confidence(ordered)))
    excess = magnitude - certified
    if excess < 0:
        excess = Decimal(0)
    penalty = (excess * Decimal(str(round(confidence, 12)))).quantize(Decimal('0.000001'))
    return InspectionEvidence(certified, certified + penalty, penalty, confidence,
                              len(candidates), observed)
