# -*- coding: utf-8 -*-
"""冒烟测试：登录、文件列表、上传下载、笔记、没配 R2 时的降级。"""
import io


def test_need_login(app_mod):
    c = app_mod.app.test_client()
    r = c.get("/")
    assert r.status_code == 302
    assert "/login" in r.headers["Location"]
    assert c.get("/api/files").status_code == 401


def test_login_wrong_and_right(app_mod):
    c = app_mod.app.test_client()
    assert c.post("/login", data={"password": "nope"}).status_code == 401
    assert c.post("/login", data={"password": "test-password"}).status_code == 302


def test_files_empty(client):
    d = client.get("/api/files").get_json()
    assert d["files"] == []
    assert d["r2_ok"] is False          # 没配 R2
    assert d["used"] == 0


def test_upload_and_download(client):
    r = client.post("/upload", data={
        "file": (io.BytesIO(b"hello whale"), "测试.txt"),
    }, content_type="multipart/form-data")
    assert r.status_code == 200
    name = r.get_json()["filename"]

    d = client.get("/api/files").get_json()
    assert [f["name"] for f in d["files"]] == [name]

    g = client.get(f"/download/{name}")
    assert g.status_code == 200
    assert g.data == b"hello whale"


def test_note_roundtrip(client):
    r = client.post("/api/note/save", json={
        "title": "周末计划", "body": "吃米饭 (๑•̀ㅂ•́)و✧", "loc": "local",
    })
    assert r.status_code == 200
    nid = r.get_json()["id"]

    d = client.get("/api/notes").get_json()
    assert [n["title"] for n in d["notes"]] == ["周末计划"]

    one = client.get(f"/api/note/{nid}?loc=local").get_json()
    assert "米饭" in one["body"]

    assert client.post("/api/note/delete", json={"id": nid, "loc": "local"}).status_code == 200
    assert client.get("/api/notes").get_json()["notes"] == []


def test_no_r2_degrades(client):
    r = client.get("/api/presign_upload/abc.txt")
    assert r.status_code == 503
    assert "R2" in r.get_json()["error"]
    m = client.get("/api/get_upload_mode").get_json()
    assert m["mode"] == "chunk"          # 没配 R2 时直接告诉前端别试直传
