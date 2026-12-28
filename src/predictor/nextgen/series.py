"""Explicit, closed list of series with nonstandard evidence and outcome definitions."""

from __future__ import annotations

from . import bls_changes, commitments, compute, expansion, rail, settlement_price, transport

# Offer new specialist data to the researcher once when it becomes available.
# This is a candidate list. It has no authority to enroll a benchmark question.
INTAKE = (
    commitments.MARGIN,
    settlement_price.AG2706,
    compute.TOP500,
    transport.IMPORTS,
    bls_changes.CPI,
    bls_changes.PAYROLLS,
    rail.BNSF,
)


def specialist(adapter: str):
    """Collection, enrollment and adjudication share this exact routing table."""
    for module in (commitments, settlement_price, compute, expansion, transport, bls_changes, rail):
        if module.supports(adapter):
            return module
    return None


def verify_projection(feed, doc: dict) -> bool:
    """Bind every supporting projection to its own stored body before either use."""
    module = specialist(feed.adapter)
    if module in (commitments, settlement_price, rail):
        module.verify_document(feed, doc)
        return True
    return False
