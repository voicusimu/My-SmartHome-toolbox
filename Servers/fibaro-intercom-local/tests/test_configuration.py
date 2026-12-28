#!/usr/bin/env python3
import base64
import importlib.util
import os
from pathlib import Path
import stat
import tempfile

spec = importlib.util.spec_from_file_location("configure", Path(__file__).resolve().parents[1] / "configure.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

args = ("10.10.10.1", "10.10.10.2", "FGIC-EXAMPLE", "Test Gate", "8558", "dummy-secret", "test-camera@example.invalid", "fake-video-secret")
with tempfile.TemporaryDirectory() as tmp:
    dst = Path(tmp) / "stage"
    m.generate(dst, *args)
    secret = dst / "secrets/fibaro-account"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert stat.S_IMODE(dst.stat().st_mode) == 0o700
    assert 'auth_pass="dummy-secret"' in secret.read_text()
    assert "outbound=\"sip:10.10.10.2:5060" in secret.read_text()
    assert "sip_listen 10.10.10.1:5079" in (dst / "cfg/config").read_text()
    assert "audio_path /cfg/no-tones" in (dst / "cfg/config").read_text()
    assert "Test%20Gate" in (dst / "hc3-doorbell.lua").read_text()
    camera_json = (dst / "homebridge-camera-audio.json").read_text()
    assert "mapaudio" in camera_json
    assert "http://127.0.0.1:8500" in camera_json
    nginx = dst / "secrets/mjpeg-nginx.conf"
    assert stat.S_IMODE(nginx.stat().st_mode) == 0o600
    token = base64.b64encode(b"test-camera@example.invalid:fake-video-secret").decode()
    assert f'Authorization "Basic {token}";' in nginx.read_text()
    assert "listen 127.0.0.1:8500;" in nginx.read_text()
    assert "proxy_pass http://10.10.10.2:8080/live/mjpeg;" in nginx.read_text()
    assert "proxy_buffering off;" in nginx.read_text()
    assert "cfg/" not in (dst / ".dockerignore").read_text()
    for path in dst.rglob("*"):
        if path.is_file() and path != secret:
            assert "dummy-secret" not in path.read_text(), path
        if path.is_file() and path != nginx:
            assert token not in path.read_text(), path
            assert "fake-video-secret" not in path.read_text(), path
            assert "test-camera@example.invalid" not in path.read_text(), path
    try:
        m.generate(dst, *args)
        raise AssertionError("overwrite not blocked")
    except FileExistsError:
        pass
    assert "dummy-secret" in secret.read_text()
    for invalid in (
        ("8.8.8.8", *args[1:]),
        (args[0], args[0], *args[2:]),
        (*args[:2], "FGIC-EXAMPLE\nconfig", *args[3:]),
        (*args[:4], "4447", *args[5:]),
        (*args[:4], "8500", *args[5:]),
        (*args[:5], 'bad"password', *args[6:]),
        (*args[:5], 'bad\\password', *args[6:]),
        (*args[:6], "user:invalid", args[-1]),
        (*args[:-1], ""),
    ):
        try:
            m.generate(Path(tmp) / "invalid", *invalid)
            raise AssertionError("invalid input accepted")
        except ValueError:
            pass
    assert not (Path(tmp) / "invalid").exists()
print("PASS: private generation, input validation, no overwrite, credentials isolated")
