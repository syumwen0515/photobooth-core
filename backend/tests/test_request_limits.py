import asyncio
import unittest

from app.request_limits import RequestBodyLimitMiddleware


class RequestBodyLimitMiddlewareTests(unittest.TestCase):
    def _scope(self, headers=None):
        return {
            "type": "http",
            "method": "POST",
            "path": "/upload",
            "headers": headers or [],
        }

    def test_rejects_declared_oversized_body_without_reading_it(self):
        async def receive():
            raise AssertionError("request body should not be read")

        async def send(message):
            messages.append(message)

        async def app(_scope, _receive, _send):
            raise AssertionError("application should not be called")

        messages = []
        middleware = RequestBodyLimitMiddleware(app, default_limit=4, route_limits={})
        asyncio.run(
            middleware(
                self._scope([(b"content-length", b"5")]),
                receive,
                send,
            )
        )

        self.assertEqual(messages[0]["status"], 413)

    def test_rejects_chunked_body_when_total_exceeds_limit(self):
        messages_in = [
            {"type": "http.request", "body": b"123", "more_body": True},
            {"type": "http.request", "body": b"456", "more_body": False},
        ]
        messages_out = []

        async def receive():
            return messages_in.pop(0)

        async def send(message):
            messages_out.append(message)

        async def app(_scope, app_receive, app_send):
            while True:
                message = await app_receive()
                if not message.get("more_body"):
                    break
            await app_send({"type": "http.response.start", "status": 200, "headers": []})

        middleware = RequestBodyLimitMiddleware(app, default_limit=5, route_limits={})
        asyncio.run(middleware(self._scope(), receive, send))

        self.assertEqual(messages_out[0]["status"], 413)

    def test_uses_route_specific_limit(self):
        messages_out = []

        async def receive():
            return {"type": "http.request", "body": b"123456", "more_body": False}

        async def send(message):
            messages_out.append(message)

        async def app(_scope, app_receive, app_send):
            await app_receive()
            await app_send({"type": "http.response.start", "status": 200, "headers": []})

        middleware = RequestBodyLimitMiddleware(
            app,
            default_limit=4,
            route_limits={("POST", "/upload"): 8},
        )
        asyncio.run(middleware(self._scope(), receive, send))

        self.assertEqual(messages_out[0]["status"], 200)


if __name__ == "__main__":
    unittest.main()
