"""Direct Meta Ad Library Intelligence & Verification System.

Every ad record in this package originates from Meta's own Ad Library:
either a GraphQL payload returned by https://www.facebook.com/ads/library/
(``/api/graphql/`` / ``search_ads``) or Meta's official ``ads_archive``
Graph API. There is no third-party ad-spy provider anywhere in this code.
"""

from .config import DIRECT_STATUS, ENDED_STATUS, INGEST_SOURCE, SOURCE_LABEL

__all__ = ["DIRECT_STATUS", "ENDED_STATUS", "INGEST_SOURCE", "SOURCE_LABEL"]
__version__ = "2.0.0"
