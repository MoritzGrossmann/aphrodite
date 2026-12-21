"""Runs inside the built image: the routes work with the real dependencies."""
import io
import sys

sys.path[:0] = ["/app/api", "/app"]

from fastapi.testclient import TestClient
from PIL import Image

import main
from app.routes import livetv

buffer = io.BytesIO()
Image.new("RGBA", (300, 100), "red").save(buffer, "PNG")
CID = "0123456789abcdef0123456789abcdef"


class Fake:
    image = buffer.getvalue()

    async def list_channels(self):
        return [{"Id": CID, "Name": "Test HD", "Height": 720, "OriginalLanguage": "de"}]

    async def get_image(self, _):
        return self.image

    async def set_image(self, _, data, content_type):
        self.image = data


assert livetv._font_path(), "badge font missing"
livetv.service.client = Fake()
livetv.service.root = livetv.Path("/tmp/livetv")
client = TestClient(main.app)
assert "Live-TV-Logos" in client.get("/live-tv").text
assert client.get("/api/v1/livetv/channels").json()[0]["detected_quality"] == "HD"
assert client.post(f"/api/v1/livetv/channels/{CID}/apply").json() == {"quality": "HD", "language": "DE"}
assert client.get(f"/api/v1/livetv/channels/{CID}/image").headers["content-type"] == "image/png"
assert client.post(f"/api/v1/livetv/channels/{CID}/logo", content=buffer.getvalue()).status_code == 200
assert client.post(f"/api/v1/livetv/channels/{CID}/restore").status_code == 200
assert client.post("/api/v1/livetv/reapply").status_code == 200
print("smoke test ok")
