"""Pruebas offline del agente cloud: carpeta local como remoto, configuración desde .env y Drive simulado."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from toolset.cloud import CloudError, CloudExecutor
from toolset.cloud.backends import DriveBackend, norm_path


@pytest.fixture()
def remote(tmp_path):
    root = tmp_path / "remoto"
    (root / "Facturas" / "2026").mkdir(parents=True)
    (root / "Facturas" / "2026" / "f1.pdf").write_bytes(b"PDF-1")
    (root / "Facturas" / "2026" / "f2.pdf").write_bytes(b"PDF-2")
    (root / "Facturas" / "notas.txt").write_text("hola")
    return root


def _executor(tmp_path, root, **settings):
    settings = {"remotes": {"nube": {"type": "local", "root": str(root)}}, "state_dir": str(tmp_path / "state"),
                "download_dir": str(tmp_path / "descargas"), **settings}
    executor = CloudExecutor(settings=settings, environ={})
    executor.sleep = lambda s: None
    return executor


def test_list_filters_and_recursive(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    out = ex.invoke("cloud_list", {"path": "nube:/Facturas", "recursive": True, "pattern": "*.pdf"})
    assert out["ok"] and out["data"]["matched"] == 2
    assert {e["remote_path"] for e in out["data"]["entries"]} == {"nube:/Facturas/2026/f1.pdf", "nube:/Facturas/2026/f2.pdf"}
    missing = ex.invoke("cloud_list", {"path": "nube:/NoExiste"})
    assert not missing["ok"] and missing["error"]["code"] == "NOT_FOUND" and missing["error"]["next"]


def test_single_remote_needs_no_prefix(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    out = ex.invoke("cloud_list", {"path": "/Facturas"})
    assert out["ok"], out


def test_download_folder_and_no_overwrite(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    first = ex.invoke("cloud_download", {"path": "nube:/Facturas/2026", "pattern": "*.pdf"})["data"]
    assert first["count"] == 2 and all(f["status"] == "downloaded" for f in first["files"])
    again = ex.invoke("cloud_download", {"path": "nube:/Facturas/2026/f1.pdf"})["data"]
    assert again["files"][0]["status"] == "already_present"
    (remote / "Facturas" / "2026" / "f1.pdf").write_bytes(b"PDF-1-nuevo")
    changed = ex.invoke("cloud_download", {"path": "nube:/Facturas/2026/f1.pdf"})["data"]["files"][0]
    assert changed["status"] == "downloaded_new_name" and changed["path"].endswith("f1_2.pdf")


def test_upload_is_idempotent_and_protects_existing(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    local = tmp_path / "informe.xlsx"
    local.write_bytes(b"datos")
    ex.begin_task("Sube el informe")
    up = ex.invoke("cloud_upload", {"local_paths": [str(local)], "remote_path": "nube:/Informes/"})
    assert up["ok"] and up["data"]["files"][0]["status"] == "uploaded"
    assert (remote / "Informes" / "informe.xlsx").read_bytes() == b"datos"
    assert ex.delivered_effects() and ex.delivered_effects()[0]["tool"] == "cloud_upload"
    same = ex.invoke("cloud_upload", {"local_paths": [str(local)], "remote_path": "nube:/Informes/"})
    assert same["data"]["files"][0]["status"] == "already_present"
    local.write_bytes(b"otros datos")
    conflict = ex.invoke("cloud_upload", {"local_paths": [str(local)], "remote_path": "nube:/Informes/"})
    assert not conflict["ok"] and conflict["error"]["code"] == "EXISTS"
    replaced = ex.invoke("cloud_upload", {"local_paths": [str(local)], "remote_path": "nube:/Informes/", "overwrite": True})
    assert replaced["data"]["files"][0]["status"] == "replaced"
    assert not list((remote / "Informes").glob("*.part"))


def test_delete_only_when_task_names_it(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    ex.begin_task("Lista las facturas")
    denied = ex.invoke("cloud_delete", {"path": "nube:/Facturas/notas.txt"})
    assert denied["error"]["code"] == "POLICY" and (remote / "Facturas" / "notas.txt").exists()
    ex.begin_task("Borra el archivo notas.txt de la carpeta Facturas")
    assert ex.invoke("cloud_delete", {"path": "nube:/Facturas/notas.txt"})["ok"]
    assert not (remote / "Facturas" / "notas.txt").exists()


def test_move_and_mkdir(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    assert ex.invoke("cloud_mkdir", {"path": "nube:/Archivo/2026"})["ok"]
    assert ex.invoke("cloud_mkdir", {"path": "nube:/Archivo/2026"})["ok"]  # ya existe: no falla
    moved = ex.invoke("cloud_move", {"source": "nube:/Facturas/2026/f1.pdf", "destination": "nube:/Archivo/2026/f1.pdf"})
    assert moved["ok"] and (remote / "Archivo" / "2026" / "f1.pdf").exists()


def test_paths_cannot_escape_root(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    assert norm_path("/a/../../b") == "/b"
    out = ex.invoke("cloud_list", {"path": "nube:/../../etc"})
    assert out["ok"] is False and out["error"]["code"] == "NOT_FOUND"  # /etc dentro de la raíz, no el del sistema


def test_env_defaults_and_secret_rules(tmp_path):
    env = {"CLOUD_SFTP_HOST": "sftp.example.com", "CLOUD_SFTP_USERNAME": "robot", "CLOUD_SFTP_PASSWORD": "pw-secreta-123",
           "MS_TENANT_ID": "t", "MS_CLIENT_ID": "c", "MS_CLIENT_SECRET": "s3cret-value", "MS_SHAREPOINT_SITE": "x.sharepoint.com/sites/A"}
    ex = CloudExecutor(environ=env, settings={"state_dir": str(tmp_path)})
    known = ex.configured()
    assert known["sftp"]["configured"] and known["sharepoint"]["configured"]
    assert known["onedrive"]["configured"] is False  # falta MS_ONEDRIVE_USER
    assert "gdrive" not in known and "ftp" not in known
    with pytest.raises(CloudError):
        CloudExecutor(environ={}, settings={"remotes": {"nas": {"type": "sftp", "host": "h", "password": "x"}}}) \
            .remote_config("nas", {"type": "sftp", "host": "h", "password": "x"})
    ex2 = CloudExecutor(environ={"NAS_PW": "valor-del-pw"}, settings={"remotes": {"nas": {
        "type": "sftp", "host": "h", "username": "u", "password_ref": "env:NAS_PW"}}})
    assert ex2.remote_config("nas", ex2.remote_definitions()["nas"])["password"] == "valor-del-pw"


def test_errors_never_leak_env_secrets(tmp_path, remote):
    ex = _executor(tmp_path, remote)
    ex.environ = {"SOME_TOKEN": "super-secreto-1234"}

    def boom(**_):
        raise RuntimeError("fallo con super-secreto-1234 dentro")
    tool = ex._tool("cloud_list", "x", __import__("toolset.cloud.executor", fromlist=["ListArgs"]).ListArgs, boom)
    text = tool.invoke({"path": "nube:/"})
    assert "super-secreto-1234" not in text and "INTERNAL" in text


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, content=b""):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.content = content or (json.dumps(body).encode() if body is not None else b"")
        self.text = self.content.decode(errors="replace")

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body

    def iter_content(self, size):
        yield self.content


class FakeDrive:
    """API v3 mínima: carpetas y archivos por id con parents."""

    def __init__(self):
        self.files = {"root": {"id": "root", "name": "/", "mimeType": "application/vnd.google-apps.folder"},
                      "d1": {"id": "d1", "name": "Informes", "mimeType": "application/vnd.google-apps.folder", "parents": ["root"]},
                      "f1": {"id": "f1", "name": "ventas.xlsx", "mimeType": "application/octet-stream", "parents": ["d1"],
                             "size": "4", "md5Checksum": "x"},
                      "g1": {"id": "g1", "name": "Hoja", "mimeType": "application/vnd.google-apps.spreadsheet", "parents": ["d1"]}}
        self.data = {"f1": b"XLSX", "g1": b"EXPORTED"}
        self.calls = []

    def post(self, url, data=None, timeout=None):
        return FakeResponse(200, {"access_token": "tok", "expires_in": 3600})

    def request(self, method, url, headers=None, timeout=None, params=None, json=None, data=None, stream=False):
        self.calls.append((method, url, params))
        params = params or {}
        if method == "GET" and url.endswith("/files"):
            q = params["q"]
            parent = q.split("'")[1]
            name = q.split("name = '")[1].rstrip("'") if "name = '" in q else None
            found = [f for f in self.files.values() if parent in f.get("parents", []) and (name is None or f["name"] == name)]
            return FakeResponse(200, {"files": found})
        if method == "GET" and url.endswith("/export"):
            return FakeResponse(200, content=self.data[url.split("/")[-2]])
        if method == "GET" and params.get("alt") == "media":
            return FakeResponse(200, content=self.data[url.split("/")[-1]])
        return FakeResponse(404, {"error": {"message": "no"}})


def test_drive_paths_and_google_export(tmp_path):
    fake = FakeDrive()
    backend = DriveBackend("gdrive", {"refresh_token": "r", "client_id": "c", "client_secret": "s"}, session=fake)
    ex = CloudExecutor(backends={"gdrive": backend}, environ={}, settings={"download_dir": str(tmp_path)})
    listing = ex.invoke("cloud_list", {"path": "gdrive:/Informes"})["data"]
    assert {e["name"] for e in listing["entries"]} == {"ventas.xlsx", "Hoja"}
    out = ex.invoke("cloud_download", {"path": "gdrive:/Informes"})["data"]
    names = sorted(Path(f["path"]).name for f in out["files"])
    assert names == ["Hoja.xlsx", "ventas.xlsx"]
    assert (tmp_path / "Hoja.xlsx").read_bytes() == b"EXPORTED"
