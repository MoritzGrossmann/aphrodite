import asyncio
import importlib.util
import io
from pathlib import Path

import pytest
from PIL import Image

spec = importlib.util.spec_from_file_location(
    "livetv_service", Path(__file__).parents[1] / "app" / "services" / "livetv_service.py")
livetv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(livetv)

CID = "0123456789abcdef0123456789abcdef"


def png(color, size=(300, 100)):
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


class FakeJellyfin:
    def __init__(self):
        self.channel = {"Id": CID, "Name": "SKY SPORT 10 HD (SAT)", "Height": 720, "OriginalLanguage": "de"}
        self.image = png("red")

    async def list_channels(self):
        return [self.channel]

    async def get_image(self, _):
        return self.image

    async def set_image(self, _, data, content_type):
        self.image = data


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def setup(tmp_path):
    client = FakeJellyfin()
    return client, livetv.LiveTvService(client, str(tmp_path))


def test_detection():
    assert livetv.detect_quality({"Height": 576}) == "SD PAL"
    assert livetv.detect_quality({"Height": 1080, "Name": "X HD"}) == "FHD"
    assert livetv.detect_quality({"Name": "ARD UHD"}) == "UHD"
    assert livetv.detect_quality({"Name": "SHDTV"}) is None
    assert livetv.detect_language({"OriginalLanguage": "deu"}) == "DE"
    assert livetv.detect_language({}) is None


def test_apply_twice_keeps_one_original_and_restores(setup):
    client, service = setup
    original = client.image
    run(service.apply(CID))
    badged = client.image
    run(service.apply(CID))
    assert client.image == badged != original
    run(service.restore(CID))
    assert client.image == original


def test_reapply_after_guide_refresh(setup):
    client, service = setup
    run(service.apply(CID))
    assert run(service.reapply_all())["unchanged"] == 1
    client.image = png("blue")  # Jellyfin replaced the logo
    assert run(service.reapply_all())["reapplied"] == 1
    run(service.restore(CID))
    assert client.image == png("blue")


def test_reapply_after_metadata_change_and_override(setup):
    client, service = setup
    run(service.apply(CID))
    client.channel["Height"] = 2160
    assert run(service.reapply_all())["reapplied"] == 1
    run(service.set_override(CID, "", "en"))
    assert run(service.apply(CID)) == {"quality": None, "language": "EN"}


def test_replace_logo_keeps_badges(setup):
    client, service = setup
    run(service.apply(CID))
    run(service.replace_logo(CID, png("green")))
    assert client.image != png("green")
    run(service.restore(CID))
    assert client.image == png("green")


def test_rejects_bad_input(setup):
    _, service = setup
    for call in (service.apply("../../etc"), service.replace_logo(CID, b"<svg/>"),
                 service.set_override(CID, "8K", None)):
        with pytest.raises(livetv.LiveTvError):
            run(call)
