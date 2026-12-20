import hashlib
import campus_ocr_manager as manager

def test_ocr_manager_rejects_bad_digest(monkeypatch, tmp_path):
    target = tmp_path / "CampusReconnectOCR.exe"
    monkeypatch.setattr(manager, "helper_path", lambda: target)
    monkeypatch.setattr(manager, "_download",
                        lambda url, limit: b"0" * 64 if url.endswith("sha256") else b"payload")
    assert manager.ensure_helper() is None
    assert not target.exists()

def test_ocr_manager_downloads_and_verifies_atomically(monkeypatch, tmp_path):
    target = tmp_path / "CampusReconnectOCR.exe"
    payload = b"MZ helper"
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(manager, "helper_path", lambda: target)
    def download(url, limit):
        return (digest + "  CampusReconnectOCR.exe\\n").encode() if url.endswith("sha256") else payload
    monkeypatch.setattr(manager, "_download", download)
    assert manager.ensure_helper() == target
    assert target.read_bytes() == payload

def test_ocr_manager_keeps_existing_helper(monkeypatch, tmp_path):
    target = tmp_path / "CampusReconnectOCR.exe"
    target.write_bytes(b"existing")
    monkeypatch.setattr(manager, "helper_path", lambda: target)
    monkeypatch.setattr(manager, "_download", lambda *a: (_ for _ in ()).throw(AssertionError()))
    assert manager.ensure_helper() == target
