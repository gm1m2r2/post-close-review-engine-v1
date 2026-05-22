"""Trustpilot review polling.

Uses the Trustpilot Business Generated Content API. Opendoor's
business unit ID lives in config. OAuth 2.0 client-credentials flow.

Setup outside this code:
  1. Create a Trustpilot Business account (lifecycle marketing presumably has one)
  2. Get the Business Unit ID for the Opendoor domain
  3. Generate API key + secret in the Trustpilot Business dashboard
  4. Store as TRUSTPILOT_API_KEY + TRUSTPILOT_API_SECRET
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Optional

import httpx

from ..models import Platform, ReviewPost
from ..observability import metrics

log = logging.getLogger(__name__)

TRUSTPILOT_API = "https://api.trustpilot.com/v1"


class TrustpilotClient:
    """Production Trustpilot client."""

    def __init__(self, api_key: str, api_secret: str, business_unit_id: str,
                 http: Optional[httpx.Client] = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.business_unit_id = business_unit_id
        self._http = http or httpx.Client(timeout=20.0)
        self._token: Optional[str] = None
        self._token_expires: float = 0.0

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expires - 60:
            return self._token
        # OAuth client credentials
        resp = self._http.post(
            f"{TRUSTPILOT_API}/oauth/oauth-business-users-for-applications/accesstoken",
            data={"grant_type": "client_credentials"},
            auth=(self.api_key, self.api_secret),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"trustpilot oauth failed: {resp.status_code} {resp.text[:200]}")
        body = resp.json()
        self._token = body["access_token"]
        self._token_expires = time.time() + int(body.get("expires_in", 3600))
        return self._token

    def poll_reviews(self, since: datetime) -> list[ReviewPost]:
        """Pull reviews posted since `since`. Trustpilot is single-domain
        so no market filter — we infer market from review metadata later
        or accept 'unknown' market and rely on timing + rating for attribution."""
        url = f"{TRUSTPILOT_API}/business-units/{self.business_unit_id}/reviews"
        results: list[ReviewPost] = []
        try:
            resp = self._http.get(
                url,
                headers={"Authorization": f"Bearer {self._get_token()}"},
                params={"perPage": 100, "orderBy": "createdat.desc"},
            )
            if resp.status_code >= 400:
                metrics.increment("trustpilot.poll.error", tags={"status": str(resp.status_code)})
                log.error("Trustpilot poll error %s: %s", resp.status_code, resp.text[:300])
                return []
            body = resp.json()
            for r in body.get("reviews", []):
                posted = datetime.fromisoformat(r["createdAt"].rstrip("Z"))
                if posted < since:
                    continue
                results.append(ReviewPost(
                    post_id=r["id"],
                    platform=Platform.TRUSTPILOT,
                    posted_at=posted,
                    rating=int(r.get("stars", 0)) or None,
                    market=r.get("location", {}).get("city") if r.get("location") else None,
                    review_text_hash=_hash_review(r.get("text")),
                ))
        except httpx.RequestError as e:
            log.error("Trustpilot poll network error: %s", e)
            metrics.increment("trustpilot.poll.error", tags={"reason": "network"})
        metrics.increment("trustpilot.poll.ok", value=len(results))
        return results


def _hash_review(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
