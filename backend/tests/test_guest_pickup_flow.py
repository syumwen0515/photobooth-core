"""客人自拍與取件：裁切位置、版型中途修改、取件統計。"""

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from app import config, photo_stats, template_store
from test_guest_features import ADMIN, CUSTOMER, _template, client  # noqa: F401


def _two_tone() -> bytes:
    """左半紅、右半藍的橫式照片，放進直式相片框時看得出裁掉哪一邊。"""
    image = Image.new("RGB", (900, 300), (220, 20, 20))
    image.paste((20, 20, 220), (450, 0, 900, 300))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


def _composite(client, template_id, positions=None, photos=1):
    data = {"template_id": template_id}
    if positions is not None:
        data["positions"] = positions
    return client.post(
        f"{CUSTOMER}/composite", data=data,
        files=[("files", (f"{index}.jpg", _two_tone(), "image/jpeg")) for index in range(photos)],
    )


@pytest.fixture
def template(client):  # noqa: F811
    client.post(f"{ADMIN}/selfie-settings", json={"enabled": True})
    tpl = _template(client)
    slot = {"slot_id": 1, "x": 0, "y": 0, "width": 50, "height": 100, "layer": "over", "photo": 1}
    response = client.put(f"{ADMIN}/templates/{tpl['id']}", json={"slots": [slot]})
    assert response.status_code == 200, response.text
    return response.json()


def _slot_colour(response):
    assert response.status_code == 200, response.text
    from app import pickup_codes
    path = config.INCOMING_DIR / pickup_codes.code_to_file[response.json()["code"]]
    red, _, blue = Image.open(path).convert("RGB").getpixel((25, 50))
    return "red" if red > blue else "blue"


def test_guest_chooses_which_side_of_the_photo_is_kept(client, template):  # noqa: F811
    assert _slot_colour(_composite(client, template["id"], "[[0, 0.5]]")) == "red"
    assert _slot_colour(_composite(client, template["id"], "[[1, 0.5]]")) == "blue"
    assert _composite(client, template["id"]).status_code == 200  # 舊頁面沒有帶位置，仍置中裁切


@pytest.mark.parametrize("positions", [
    "[[2, 0]]", "[[-0.1, 0]]", "[[NaN, 0]]", "[]", "[[0, 0], [0, 0]]", "[[0]]", "[null]", "{}", "5", "x",
    '[["a", "b"]]', "[[1" + "0" * 400 + ", 0]]",
])
def test_bad_crop_positions_are_rejected(client, template, positions):  # noqa: F811
    assert _composite(client, template["id"], positions).status_code == 422
    assert list(config.INCOMING_DIR.iterdir()) == []


def test_changed_and_deleted_templates_have_their_own_status(client, template):  # noqa: F811
    assert _composite(client, template["id"], photos=2).status_code == 409
    client.delete(f"{ADMIN}/templates/{template['id']}")
    assert _composite(client, template["id"]).status_code == 404


def test_template_deleted_while_composing_is_not_a_server_error(client, template):  # noqa: F811
    Path(template_store.template_path(template["id"])).unlink()
    assert _composite(client, template["id"]).status_code == 404


def test_full_disk_is_distinguishable(client, template):  # noqa: F811
    with patch("app.storage_space.status", return_value={"blocked": True, "free_bytes": 0}):
        response = _composite(client, template["id"])
    assert response.status_code == 503 and response.json()["storage"] is True


def test_prefetch_is_not_a_pickup_until_the_guest_saves(client, template):  # noqa: F811
    code = _composite(client, template["id"]).json()["code"]

    def picked():
        return photo_stats.summary()["totals"]["picked"]

    assert client.get(f"/api/photo/{code}?dl=1&prefetch=1").status_code == 200
    assert client.get(f"/api/photo/{code}/thumb").status_code == 200
    assert picked() == 0
    for _ in range(2):
        assert client.post(f"/api/photo/{code}/picked").status_code == 204
    assert picked() == 1


def test_picked_needs_a_real_code_and_our_own_page(client, template):  # noqa: F811
    code = _composite(client, template["id"]).json()["code"]
    assert client.post("/api/photo/ZZZZZZ/picked").status_code == 404
    response = client.post(f"/api/photo/{code}/picked", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert photo_stats.summary()["totals"]["picked"] == 0
