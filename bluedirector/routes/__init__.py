"""REST routers — one module per route domain, wired in ``server``.

Every route path/method/response shape is unchanged from the old
monolithic ``server.py``; declaration order inside each module keeps
the original matching semantics (``{ref:path}`` routes stay last).
"""
