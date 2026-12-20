import json
from types import SimpleNamespace as NS

import campus_captcha as captcha


def test_ocr_extension_valid_four_digits(monkeypatch, tmp_path):
    helper = tmp_path / "CampusReconnectOCR.exe"
    helper.write_bytes(b"MZ")
    monkeypatch.setenv("CAMPUSRECONNECT_OCR_HELPER", str(helper))
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return NS(returncode=0, stdout=json.dumps({"code": "1234"}))
    monkeypatch.setattr(captcha.subprocess, "run", run)
    assert captcha.recognize_digits(b"image") == "1234"
    assert calls[0][0] == [str(helper)]
    assert calls[0][1]["shell"] is False


def test_ocr_extension_rejects_bad_response_and_uses_local(monkeypatch, tmp_path):
    helper = tmp_path / "CampusReconnectOCR.exe"
    helper.write_bytes(b"MZ")
    monkeypatch.setenv("CAMPUSRECONNECT_OCR_HELPER", str(helper))
    monkeypatch.setattr(captcha.subprocess, "run",
                        lambda *args, **kwargs: NS(returncode=0, stdout='{"code":"12"}'))
    monkeypatch.setattr(captcha, "_OCR", NS(classification=lambda image: "5678"))
    monkeypatch.setattr(captcha, "_image_variants", lambda image: [image])
    assert captcha.recognize_digits(b"image") == "5678"


def test_ocr_extension_timeout_uses_local_fallback(monkeypatch, tmp_path):
    helper = tmp_path / "CampusReconnectOCR.exe"
    helper.write_bytes(b"MZ")
    monkeypatch.setenv("CAMPUSRECONNECT_OCR_HELPER", str(helper))
    def timeout(*args, **kwargs):
        raise captcha.subprocess.TimeoutExpired(args[0], 8)
    monkeypatch.setattr(captcha.subprocess, "run", timeout)
    monkeypatch.setattr(captcha, "_OCR", NS(classification=lambda image: "2468"))
    monkeypatch.setattr(captcha, "_image_variants", lambda image: [image])
    assert captcha.recognize_digits(b"image") == "2468"
