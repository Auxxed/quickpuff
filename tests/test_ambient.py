"""Theme and music lights: palettes from the Omarchy theme and album art, the
rules for fetching art, and the daemon keeping the lantern on them."""

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import threading

import pytest

from quickpuff import ambient, moods
from quickpuff.daemon import QuickPuffDaemon
from quickpuff.paths import load_config
from quickpuff.proc import run_bounded

THEME = """mode = "dark"
accent = "#e68e0d"
background = "#121212"
foreground = "#bebebe"
blue = "#3b82f6"
magenta = "#d35f5f"
green = "#ffc107"
cyan = "#bebebe"
"""


def write_theme(root, text=THEME):
    theme = root / "omarchy/current/theme"
    theme.mkdir(parents=True, exist_ok=True)
    (theme / "colors.toml").write_text(text)
    return theme


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state"


def hue(color):
    return moods._rgb_to_lch(moods._hex_to_triple(color))[2]


# ------------------------------------------------------------- palettes

def test_theme_palette_leads_with_the_accent_and_skips_greys(state):
    write_theme(state)
    palette = ambient.theme_palette()
    assert 1 < len(palette) <= 3
    assert abs(hue(palette[0]) - hue("#e68e0d")) < 6
    for color in palette:
        lightness, chroma, _ = moods._rgb_to_lch(moods._hex_to_triple(color))
        assert lightness >= 55 and chroma >= 30


def test_no_theme_no_palette(state):
    assert ambient.theme_palette() is None


def test_a_symlinked_theme_file_is_refused(state, tmp_path):
    theme = state / "omarchy/current/theme"
    theme.mkdir(parents=True)
    (tmp_path / "elsewhere.toml").write_text(THEME)
    os.symlink(tmp_path / "elsewhere.toml", theme / "colors.toml")
    assert ambient.theme_palette() is None


WAL = {
    "special": {"background": "#1a1b26", "foreground": "#c0caf5"},
    "colors": {f"color{i}": c for i, c in enumerate(
        ["#15161e", "#f7768e", "#9ece6a", "#e0af68", "#7aa2f7", "#bb9af7", "#7dcfff", "#a9b1d6",
         "#414868", "#ff899d", "#9fe044", "#faba4a", "#8db0ff", "#c7a9ff", "#a4daff", "#c0caf5"]
    )},
}


def write_wal(data=WAL):
    wal = Path(os.environ["XDG_CACHE_HOME"]) / "wal"
    wal.mkdir(parents=True, exist_ok=True)
    (wal / "colors.json").write_text(json.dumps(data) if not isinstance(data, str) else data)


def test_without_omarchy_the_palette_comes_from_pywal(state):
    write_wal()
    palette = ambient.theme_palette()
    assert palette and len(palette) <= 3
    # No accent in pywal's file: its bright blue leads.
    assert abs(hue(palette[0]) - hue("#8db0ff")) < 8


def test_an_omarchy_theme_wins_over_pywal(state):
    write_wal()
    write_theme(state)
    assert abs(hue(ambient.theme_palette()[0]) - hue("#e68e0d")) < 6


def test_parse_wal_takes_only_hex_colours_it_knows():
    data = {"colors": {"color4": "#7AA2F7", "color12": "blue", "color5": "#bb9af7\n", "color0": "#000000"}}
    assert ambient.parse_wal(json.dumps(data)) == {"blue": "#7aa2f7"}
    assert ambient.parse_wal("not json") == {}
    assert ambient.parse_wal("[1, 2]") == {}


def test_a_symlinked_wal_file_is_refused(state, tmp_path):
    wal = Path(os.environ["XDG_CACHE_HOME"]) / "wal"
    wal.mkdir(parents=True)
    (tmp_path / "elsewhere.json").write_text(json.dumps(WAL))
    os.symlink(tmp_path / "elsewhere.json", wal / "colors.json")
    assert ambient.theme_palette() is None


def test_parse_theme_takes_only_hex_colours():
    assert ambient.parse_theme('accent = "#ABCDEF"\nmode = "dark"\nbad = "#zzzzzz"\n') == {"accent": "#abcdef"}


def pixels(*runs):
    return b"".join(bytes(rgb) * n for rgb, n in runs)


def test_art_palette_most_present_vivid_colour_first():
    art = pixels(((220, 30, 40), 300), ((30, 60, 230), 150), ((128, 128, 128), 126))
    palette = ambient.art_palette(art)
    assert len(palette) == 2
    assert hue(palette[0]) < 45 or hue(palette[0]) > 340   # red
    assert 250 < hue(palette[1]) < 310                     # blue


def test_grey_art_has_no_palette():
    assert ambient.art_palette(pixels(((40, 40, 40), 300), ((200, 200, 200), 276))) is None


# ------------------------------------------------------------- fetching art

@pytest.mark.parametrize("url", [
    "http://i.scdn.co/image/x",                  # not HTTPS
    "https://example.com/cover.jpg",             # not a cover-art host
    "https://user@i.scdn.co/image/x",            # credentials
    "https://i.scdn.co:8443/image/x",            # another port
    "https://i.scdn.co.evil.example/image/x",    # lookalike host
    "ftp://i.scdn.co/x",
    "file://otherhost/tmp/x.jpg",
    "file:relative.jpg",
])
def test_art_from_anywhere_else_is_left_alone(url, monkeypatch):
    monkeypatch.setattr(ambient.urllib.request, "build_opener", lambda *a: pytest.fail("no fetch"))
    assert ambient.fetch_art(url) is None


def _sample_bmp() -> bytes:
    # Minimal 26-byte BMP header with BITMAPINFOHEADER (40)
    return b"BM" + b"\x00" * 12 + struct.pack("<I", 40) + b"\x00" * 8


def test_local_art_is_read_but_not_through_a_symlink(tmp_path):
    cover = tmp_path / "cover.jpg"
    jpeg = b"\xff\xd8\xff\xe0jpegbytes"
    cover.write_bytes(jpeg)
    assert ambient.fetch_art(cover.as_uri()) == jpeg
    os.symlink(cover, tmp_path / "link.jpg")
    assert ambient.fetch_art((tmp_path / "link.jpg").as_uri()) is None


@pytest.mark.parametrize("payload,expected", [
    (b"\x89PNG\r\n\x1a\nrest", ("png_pipe", "png")),
    (b"\xff\xd8\xff\xe0rest", ("jpeg_pipe", "mjpeg")),
    (b"RIFF\x10\x00\x00\x00WEBPVP8 ", ("webp_pipe", "webp")),
    (b"GIF87a\x01\x00\x01\x00", ("gif", "gif")),
    (b"GIF89a\x01\x00\x01\x00", ("gif", "gif")),
    (_sample_bmp(), ("bmp_pipe", "bmp")),
])
def test_image_format_recognises_safe_raster_formats(payload, expected):
    assert ambient.image_format(payload) == expected


@pytest.mark.parametrize("payload", [
    b"",
    b"plain text",
    b"#EXTM3U\n#EXT-X-VERSION:3\nfile:///etc/passwd\n",
    b"ffconcat version 1.0\nfile '/etc/passwd'\n",
    b'<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd"/></svg>',
    b'<?xml version="1.0"?><MPD/>',
    b"<html><body>not an image</body></html>",
    b"RIFF\x10\x00\x00\x00AVI LIST",
    b"RIFF\x10\x00\x00\x00WAVEfmt ",
    b"BMshort",
    b"BM" + b"\x00" * 12 + struct.pack("<I", 999) + b"\x00" * 8,
    b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00",
])
def test_image_format_refuses_non_image_and_playlist_payloads(payload):
    assert ambient.image_format(payload) is None


@pytest.mark.parametrize("payload", [
    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:1,\nfile:///etc/passwd\n",
    b"ffconcat version 1.0\nfile '/etc/passwd'\n",
    b'<svg xmlns="http://www.w3.org/2000/svg"><image href="http://127.0.0.1/x"/></svg>',
    b"not an image",
])
def test_fetch_art_refuses_local_non_image_disguised_as_jpg(tmp_path, payload):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(payload)
    assert ambient.fetch_art(cover.as_uri()) is None


def test_fetch_art_refuses_nul_in_file_url():
    assert ambient.fetch_art("file:///tmp/cover%00.jpg") is None


def test_fetch_art_https_verifies_image_magic_bytes(monkeypatch):
    class FakeResp:
        status = 200

        def __init__(self, body):
            self._body = body

        def read(self, n=-1):
            return self._body[:n] if n >= 0 else self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    body = {"data": b"#EXTM3U\nhttp://127.0.0.1/ssrf\n"}

    class FakeOpener:
        def open(self, req, timeout=None):
            return FakeResp(body["data"])

    monkeypatch.setattr(ambient.urllib.request, "build_opener", lambda *a: FakeOpener())
    assert ambient.fetch_art("https://i.scdn.co/image/cover.jpg") is None
    body["data"] = b"\x89PNG\r\n\x1a\nvalidpng"
    assert ambient.fetch_art("https://i.scdn.co/image/cover.jpg") == body["data"]


@pytest.mark.parametrize("payload,demuxer,codec", [
    (b"\x89PNG\r\n\x1a\nrest", "png_pipe", "png"),
    (b"\xff\xd8\xff\xe0rest", "jpeg_pipe", "mjpeg"),
    (b"RIFF\x10\x00\x00\x00WEBPVP8 ", "webp_pipe", "webp"),
    (b"GIF89a\x01\x00\x01\x00", "gif", "gif"),
    (_sample_bmp(), "bmp_pipe", "bmp"),
])
def test_thumbnail_locks_ffmpeg_protocol_format_and_codec(monkeypatch, payload, demuxer, codec):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return 0, b"\xaa" * (ambient.THUMB * ambient.THUMB * 3)

    monkeypatch.setattr(ambient, "run_bounded", fake_run)
    out = ambient.thumbnail(payload)
    assert out == b"\xaa" * (ambient.THUMB * ambient.THUMB * 3)
    argv = seen["argv"]
    in_idx = argv.index("-i")
    assert argv[in_idx + 1] == "pipe:0"
    assert "-nostdin" in argv[:in_idx]
    assert argv[argv.index("-protocol_whitelist") + 1] == "pipe"
    assert argv.index("-protocol_whitelist") < in_idx
    assert argv[argv.index("-format_whitelist") + 1] == demuxer
    assert argv.index("-format_whitelist") < in_idx
    assert argv[argv.index("-codec_whitelist") + 1] == codec
    assert argv.index("-codec_whitelist") < in_idx
    assert argv[argv.index("-f") + 1] == demuxer
    assert argv.index("-f") < in_idx
    assert argv[argv.index("-max_pixels") + 1] == str(ambient.ART_MAX_PIXELS)
    assert argv.index("-max_pixels") < in_idx
    assert "-an" in argv and "-sn" in argv and "-dn" in argv


@pytest.mark.parametrize("bad", [
    b"",
    b"#EXTM3U\n#EXT-X-VERSION:3\nfile:///etc/passwd\n",
    b"ffconcat version 1.0\nfile 'preview.png'\n",
    b'<svg xmlns="http://www.w3.org/2000/svg"/>',
    b"\x89PNG\r\n\x1a\n" + b"\x00" * ambient.ART_MAX_BYTES,
])
def test_thumbnail_refuses_bad_or_oversized_input_without_running_ffmpeg(monkeypatch, bad):
    monkeypatch.setattr(ambient, "run_bounded", lambda *a, **k: pytest.fail("ffmpeg must not run"))
    assert ambient.thumbnail(bad) is None


HAS_FFMPEG = Path(ambient.FFMPEG).exists()


def _encode_sample_image(tmp_path: Path, ext: str, color: str = "red") -> bytes:
    out_path = tmp_path / f"sample.{ext}"
    subprocess.run(
        [
            ambient.FFMPEG, "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=16x16:d=0.04",
            "-frames:v", "1", str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path.read_bytes()


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("ext", ["png", "jpg", "webp", "gif", "bmp"])
def test_thumbnail_real_ffmpeg_decodes_all_allowed_formats(tmp_path, ext):
    data = _encode_sample_image(tmp_path, ext, color="red")
    thumb = ambient.thumbnail(data)
    assert thumb is not None
    assert len(thumb) == ambient.THUMB * ambient.THUMB * 3
    palette = ambient.art_palette(thumb)
    assert palette and (hue(palette[0]) < 45 or hue(palette[0]) > 340)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_thumbnail_real_ffmpeg_blocks_playlists_concat_and_polyglots(tmp_path):
    secret = tmp_path / "secret.png"
    secret.write_bytes(_encode_sample_image(tmp_path, "png", color="blue"))

    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payloads = [
            f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\nhttp://127.0.0.1:{port}/hls\n#EXT-X-ENDLIST\n".encode(),
            f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\nfile://{secret}\n#EXT-X-ENDLIST\n".encode(),
            f"ffconcat version 1.0\nfile '{secret}'\n".encode(),
            f'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><image href="http://127.0.0.1:{port}/svg" width="32" height="32"/></svg>'.encode(),
            # Polyglots with valid raster headers followed by playlist/concat directives:
            b"\x89PNG\r\n\x1a\n#EXTM3U\nhttp://127.0.0.1:" + str(port).encode() + b"/poly-png\n",
            b"\xff\xd8\xff\xe0ffconcat version 1.0\nfile '" + str(secret).encode() + b"'\n",
        ]
        for payload in payloads:
            assert ambient.thumbnail(payload) is None
        assert hits == []
    finally:
        server.shutdown()
        server.server_close()


def test_known_hosts_include_suffixes():
    assert ambient._art_host_ok("is3-ssl.mzstatic.com")
    assert not ambient._art_host_ok("mzstatic.com.example")


def test_run_bounded_feeds_stdin_and_returns_bytes():
    assert run_bounded(["/usr/bin/cat"], timeout=5, stdin_bytes=b"\x00\x01abc", text=False) == (0, b"\x00\x01abc")


# ------------------------------------------------------------- the daemon

class LanternPeak:
    is_connected = True

    def __init__(self):
        self.own = b"\xa1\x63own\x01"
        self.lights = []
        self.raw_back = []

    async def get_lantern_light_raw(self):
        return self.own

    async def set_lantern_light(self, colors, *, style="fade", tempo=0.3, show=False):
        self.lights.append(list(colors))

    async def set_lantern_light_raw(self, raw, *, show=False):
        self.raw_back.append(raw)


def daemon(tmp_path, peak):
    d = QuickPuffDaemon(sock=tmp_path / "quickpuff.sock")
    d._desktop_notify = lambda *a, **k: None
    d.device = peak
    return d


def step(d):
    asyncio.run(d._ambient_step())


def test_off_by_default_and_leaves_the_lantern_alone(tmp_path, state):
    write_theme(state)
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    assert d.status["theme_light"] is False and d.status["music_light"] is False
    step(d)
    assert peak.lights == [] and peak.raw_back == []


def test_theme_light_keeps_the_lantern_light_then_follows_the_theme(tmp_path, state):
    write_theme(state)
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    asyncio.run(d._set_ambient("theme_light", True))
    step(d)
    assert peak.lights == [ambient.theme_palette()]
    assert load_config()["lantern_before"] == peak.own.hex()
    assert d.status["ambient"]["source"] == "theme"
    step(d)
    assert len(peak.lights) == 1               # unchanged: nothing written again
    write_theme(state, 'accent = "#22c55e"\n')
    step(d)
    assert len(peak.lights) == 2 and abs(hue(peak.lights[-1][0]) - hue("#22c55e")) < 8


def test_turning_both_off_gives_the_lantern_its_own_light_back(tmp_path, state):
    write_theme(state)
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    asyncio.run(d._set_ambient("theme_light", True))
    step(d)
    asyncio.run(d._set_ambient("theme_light", False))
    step(d)
    assert peak.raw_back == [peak.own]
    assert "lantern_before" not in load_config()
    assert d.status["ambient"] is None


def test_music_overrides_the_theme_while_something_plays(tmp_path, state):
    write_theme(state)
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    asyncio.run(d._set_ambient("theme_light", True))
    asyncio.run(d._set_ambient("music_light", True))
    playing = {"value": (["#ff0044", "#2244ff"], "Artist — Song")}

    async def music():
        return playing["value"]

    d._music_palette = music
    step(d)
    assert peak.lights[-1] == ["#ff0044", "#2244ff"]
    assert d.status["ambient"] == {"source": "music", "colors": ["#ff0044", "#2244ff"], "track": "Artist — Song"}
    playing["value"] = (None, "")
    step(d)
    assert peak.lights[-1] == ambient.theme_palette()


def test_a_resting_peak_is_never_woken_for_it(tmp_path, state):
    write_theme(state)
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    asyncio.run(d._set_ambient("theme_light", True))
    d._resting = True
    step(d)
    assert peak.lights == []


def test_music_palette_never_sends_non_image_art_to_thumbnail(tmp_path, monkeypatch):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"#EXTM3U\n#EXT-X-VERSION:3\nfile:///etc/passwd\n")
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    d._session_bus = object()

    async def fake_now_playing(_bus):
        return {"art": cover.as_uri(), "track": "Artist — Song"}

    monkeypatch.setattr(ambient, "now_playing", fake_now_playing)
    monkeypatch.setattr(ambient, "thumbnail", lambda _img: pytest.fail("thumbnail must not run"))
    assert asyncio.run(d._music_palette()) == (None, "Artist — Song")

    # Even if fetch_art somehow yielded unvalidated bytes, daemon still refuses before thumbnail.
    d._art_seen = ("", None)
    monkeypatch.setattr(ambient, "fetch_art", lambda _url: b"ffconcat version 1.0\nfile '/etc/passwd'\n")
    assert asyncio.run(d._music_palette()) == (None, "Artist — Song")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_music_palette_decodes_valid_local_cover_art(tmp_path, monkeypatch):
    cover = tmp_path / "cover.png"
    cover.write_bytes(_encode_sample_image(tmp_path, "png", color="red"))
    peak = LanternPeak()
    d = daemon(tmp_path, peak)
    d._session_bus = object()

    async def fake_now_playing(_bus):
        return {"art": cover.as_uri(), "track": "Artist — Red"}

    monkeypatch.setattr(ambient, "now_playing", fake_now_playing)
    colors, track = asyncio.run(d._music_palette())
    assert track == "Artist — Red"
    assert colors and (hue(colors[0]) < 45 or hue(colors[0]) > 340)
