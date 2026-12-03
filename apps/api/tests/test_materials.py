"""Uploaded source durability."""

from test_modeling import ROOT

from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID

CONTENT = "# 虚构材料\n\n客户编号与订单金额。"


def upload(client, name="虚构材料.md"):
    response = client.post(ROOT + "/materials", params={"name": name}, content=CONTENT)
    assert response.status_code == 201, response.text
    return response.json()


def source_path(client, material):
    root = client.app.state.settings.data_dir.resolve()
    return root / str(DEMO_WORKSPACE_ID) / (material["sha256"] + ".md")


def test_download_rebuilds_lost_source_and_reupload_restores_it(client):
    material = upload(client)
    path = source_path(client, material)
    assert path.is_file()

    path.unlink()
    download = client.get(ROOT + f"/materials/{material['id']}")
    assert download.status_code == 200
    assert download.text == CONTENT
    assert path.read_text(encoding="utf-8") == CONTENT

    path.unlink()
    again = upload(client)
    assert again["id"] == material["id"]
    assert path.read_text(encoding="utf-8") == CONTENT
