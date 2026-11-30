"""Google Drive connector against a fake Drive v3 service (no network, no credentials)."""

from __future__ import annotations

import pytest

from vspm.integrations.documents import DocumentSourceError, GoogleDriveSource

FOLDER = "FOLDER_ID_123"


class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeFiles:
    def __init__(self, files, content):
        self.files_ = files
        self.content = content
        self.list_kwargs = None

    def list(self, **kw):
        self.list_kwargs = kw
        ordered = sorted(self.files_, key=lambda f: f["createdTime"], reverse=True)
        return FakeRequest({"files": ordered[: kw["pageSize"]]})

    def get_media(self, fileId, **kw):
        return FakeRequest(self.content.get(fileId, RuntimeError("404 not found")))


class FakeService:
    def __init__(self, files, content):
        self._files = FakeFiles(files, content)

    def files(self):
        return self._files


def drive_files(n=7):
    return [{"id": f"id{i}", "name": f"scan_{i}.pdf", "mimeType": "application/pdf",
             "createdTime": f"2026-10-{10 + i:02d}T08:00:00Z", "modifiedTime": f"2026-10-{10 + i:02d}T08:00:00Z",
             "md5Checksum": f"md5-{i}", "size": "1234"} for i in range(n)]


def test_lists_five_latest_scans_in_the_folder_only():
    svc = FakeService(drive_files(7), {})
    docs = GoogleDriveSource.with_service(FOLDER, svc).list_latest(5)
    assert [d.name for d in docs] == ["scan_6.pdf", "scan_5.pdf", "scan_4.pdf", "scan_3.pdf", "scan_2.pdf"]
    kw = svc.files().list_kwargs
    assert f"'{FOLDER}' in parents" in kw["q"] and "trashed = false" in kw["q"]
    assert "application/pdf" in kw["q"] and "image/" in kw["q"]
    assert kw["orderBy"] == "createdTime desc" and kw["pageSize"] == 5
    assert kw["supportsAllDrives"] and "md5Checksum" in kw["fields"]
    assert docs[0].revision == "md5-6" and docs[0].uploaded_at == "2026-10-16T08:00:00Z"


def test_revision_falls_back_when_no_checksum():
    f = drive_files(1)
    del f[0]["md5Checksum"]
    f[0]["headRevisionId"] = "rev-9"
    assert GoogleDriveSource.with_service(FOLDER, FakeService(f, {})).list_latest(5)[0].revision == "rev-9"


def test_download_and_errors():
    src = GoogleDriveSource.with_service(FOLDER, FakeService(drive_files(2), {"id1": b"%PDF-1.4 data"}))
    docs = src.list_latest(5)
    assert src.download(docs[0]) == b"%PDF-1.4 data"
    with pytest.raises(DocumentSourceError, match="Download failed"):
        src.download(docs[1])


def test_listing_error_is_reported():
    class Broken(FakeService):
        def files(self):
            class F:
                def list(self, **kw):
                    return FakeRequest(RuntimeError("403 insufficient permissions"))
            return F()
    with pytest.raises(DocumentSourceError, match="403"):
        GoogleDriveSource.with_service(FOLDER, Broken([], {})).list_latest(5)


def test_missing_configuration_is_reported(tmp_path):
    with pytest.raises(DocumentSourceError, match="FOLDER_ID"):
        GoogleDriveSource("", "service_account", tmp_path / "x.json", tmp_path / "t.json")
    with pytest.raises(DocumentSourceError, match="credentials file not found"):
        GoogleDriveSource(FOLDER, "service_account", tmp_path / "missing.json", tmp_path / "t.json")


# ---- service-account key pasted into the Streamlit secrets ------------------------------------------
import json as _json  # noqa: E402

from vspm.integrations.documents import parse_service_account_json  # noqa: E402

KEY = {"type": "service_account", "project_id": "p", "private_key_id": "abc",
       "private_key": "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n",
       "client_email": "vspm-scans@p.iam.gserviceaccount.com", "token_uri": "https://oauth2.googleapis.com/token"}


def test_service_account_key_as_downloaded():
    assert parse_service_account_json(_json.dumps(KEY, indent=2))["client_email"] == KEY["client_email"]


def test_service_account_key_pasted_between_double_quotes_toml_turned_newlines_real():
    # TOML """...""" converts the \n escapes of the private key into real line breaks: strict JSON refuses it.
    raw = _json.dumps(KEY, indent=2).replace("\\n", "\n")
    with pytest.raises(ValueError):
        _json.loads(raw)
    info = parse_service_account_json(raw)
    assert info["private_key"].startswith("-----BEGIN PRIVATE KEY-----\nMII")


def test_service_account_key_wrapped_in_quotes_and_spaces():
    assert parse_service_account_json("  '" + _json.dumps(KEY) + "'  ")["type"] == "service_account"


def test_wrong_files_and_broken_json_explained_without_showing_the_key():
    oauth_client = {"web": {"client_id": "x", "client_secret": "SECRET-VALUE"}}
    with pytest.raises(DocumentSourceError, match="not a service-account key"):
        parse_service_account_json(_json.dumps(oauth_client))
    broken = _json.dumps(KEY)[:-5]
    with pytest.raises(DocumentSourceError) as e:
        parse_service_account_json(broken)
    assert "line" in str(e.value) and "MIIEvQIBADAN" not in str(e.value)
    with pytest.raises(DocumentSourceError, match="starting with"):
        parse_service_account_json("credentials/google_service_account.json")


# ---- recursive listing: PG/… and VS/… with nested subfolders, only .jpg, newest 10 ------------------
import re as _re  # noqa: E402

FOLDER_MIME = "application/vnd.google-apps.folder"


class TreeFiles:
    """Fake Drive files() that evaluates the queries the connector sends."""

    def __init__(self, items):
        self.items = items
        self.queries = []

    def list(self, **kw):
        q = kw["q"]
        self.queries.append(q)
        parents = set(_re.findall(r"'([^']+)' in parents", q))
        res = [f for f in self.items if set(f["parents"]) & parents and not f.get("trashed")]
        if f"mimeType = '{FOLDER_MIME}'" in q:
            res = [f for f in res if f["mimeType"] == FOLDER_MIME]
        else:
            mimes = _re.findall(r"mimeType = '([^']+)'", q)
            res = [f for f in res if f["mimeType"] in mimes]
        if kw.get("orderBy") == "createdTime desc":
            res.sort(key=lambda f: f["createdTime"], reverse=True)
        return FakeRequest({"files": res[: kw["pageSize"]]})


def tree_service():
    items = []

    def folder(fid, name, parent):
        items.append({"id": fid, "name": name, "mimeType": FOLDER_MIME, "parents": [parent], "createdTime": "2026"})

    def scan(fid, name, parent, day, mime="image/jpeg"):
        items.append({"id": fid, "name": name, "mimeType": mime, "parents": [parent],
                      "createdTime": f"2026-10-{day:02d}T08:00:00Z", "md5Checksum": f"m{fid}", "size": "10"})

    folder("pg", "PG", FOLDER)
    folder("vs", "VS", FOLDER)
    folder("pg-oct", "ΟΚΤΩΒΡΙΟΣ", "pg")
    folder("pg-oct-w1", "ΕΒΔ 1", "pg-oct")
    folder("vs-a", "ΠΕΛΑΤΗΣ Α", "vs")
    day = 1
    for parent in ("pg", "pg-oct", "pg-oct-w1", "vs", "vs-a"):
        for k in range(3):
            scan(f"{parent}-{k}", f"scan{k}.jpg", parent, day)
            day += 1
    scan("pdf1", "newest.pdf", "vs-a", 30, mime="application/pdf")  # newest, but not a .jpg
    scan("png1", "newer.png", "pg", 29, mime="image/png")
    scan("old-root", "root.jpg", FOLDER, 0 + 1)
    svc = FakeService([], {})
    svc._files = TreeFiles(items)
    return svc


def test_recursive_latest_jpgs_from_all_subfolders():
    svc = tree_service()
    src = GoogleDriveSource.with_service(FOLDER, svc, recursive=True, file_types=["jpg"])
    docs = src.list_latest(10)
    assert len(docs) == 10 and all(d.mime_type == "image/jpeg" for d in docs)
    days = [d.uploaded_at for d in docs]
    assert days == sorted(days, reverse=True) and days[0] == "2026-10-15T08:00:00Z"
    assert docs[0].name == "VS/ΠΕΛΑΤΗΣ Α/scan2.jpg"  # path below the scans folder is shown
    assert any(d.name.startswith("PG/ΟΚΤΩΒΡΙΟΣ/ΕΒΔ 1/") for d in docs)
    assert all("trashed = false" in q for q in svc.files().queries)


def test_non_recursive_and_type_filter():
    svc = tree_service()
    assert [d.name for d in GoogleDriveSource.with_service(FOLDER, svc, file_types=["jpg"]).list_latest(10)] == ["root.jpg"]
    with pytest.raises(DocumentSourceError, match="Unknown file types"):
        GoogleDriveSource.with_service(FOLDER, svc, file_types=["docx"]).list_latest(10)


def test_folder_tree_is_cached():
    svc = tree_service()
    src = GoogleDriveSource.with_service(FOLDER, svc, recursive=True, file_types=["jpg"])
    src.list_latest(10)
    n = len(svc.files().queries)
    src.list_latest(10)
    folder_queries = [q for q in svc.files().queries[n:] if FOLDER_MIME in q]
    assert folder_queries == []  # second refresh: only the file query, no tree walk


def test_each_thread_gets_its_own_drive_client(monkeypatch):
    """httplib2 is not thread-safe: the page and the photo-stamp worker sharing one Drive client crashed the
    server (segmentation fault). Every thread must build and keep its own client."""
    import threading
    built = []

    def fake_build(*a, **k):
        built.append(threading.get_ident())
        return object()

    src = GoogleDriveSource.__new__(GoogleDriveSource)
    src._creds, src._build, src._local = None, fake_build, threading.local()
    main = src.service
    assert src.service is main  # kept within a thread
    other = []
    t = threading.Thread(target=lambda: other.append(src.service))
    t.start()
    t.join()
    assert other[0] is not main and len(built) == 2
