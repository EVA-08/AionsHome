"""Business services shared by route modules.

Dependency direction is ``routes -> services -> repositories/providers``.
Service modules must not import FastAPI; keep HTTP parsing and response
shaping in the route layer.
"""
