"""Optional URL prefix support for hosts that serve an app under a path, e.g. https://host/my-app/api/health.

If the ingress strips the prefix before forwarding, nothing is needed. If it forwards the full path, set BASE_PATH=/my-app and
this wrapper removes the prefix. Paths without the prefix pass through unchanged, so both forms keep working.
"""


class StripPrefix:
    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = "/" + prefix.strip("/") if prefix.strip("/") else ""

    async def __call__(self, scope, receive, send):
        if self.prefix and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix):] or "/"
                raw = scope.get("raw_path")
                if raw:
                    scope["raw_path"] = raw[len(self.prefix.encode()):] or b"/"
                scope["root_path"] = self.prefix
        await self.app(scope, receive, send)
