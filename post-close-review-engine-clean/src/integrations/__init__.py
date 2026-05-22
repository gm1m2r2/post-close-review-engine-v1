"""Third-party service integrations.

Each integration is self-contained: a client class that handles authentication,
request shaping, retries, and webhook signature verification. The pipeline
talks to these through narrow protocols defined in src/sender.py and
src/attribution.py, so we can swap or fake any of them in tests.
"""
