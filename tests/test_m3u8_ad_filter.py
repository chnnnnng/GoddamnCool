import asyncio

from app.play_urls.ad_filter import parse_media_playlist, rewrite_media_playlist, _detect_splice_blocks


def _make_lz_style_playlist():
    # Normal segments 000000-000074, then injected ad block, then resumes 000075...
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:6",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    # 75 normal segments (0-74) * 4s = 300s then 75th is 4s => idx74 ends at 304s
    for i in range(75):
        lines.append("#EXTINF:4.000000,")
        lines.append(f"4f0d44fa18c{i:06d}.ts")
    # injected ad block
    lines.append("#EXT-X-DISCONTINUITY")
    for i in range(6):
        lines.append("#EXTINF:4.000000,")
        lines.append(f"/20261003/84_9109598f/2000k/hls/751808405d700000{i}.ts")
    lines.append("#EXTINF:1.760000,")
    lines.append("/20261003/84_9109598f/2000k/hls/751808405d7000006.ts")
    lines.append("#EXT-X-DISCONTINUITY")
    # resume normal
    for i in range(75, 100):
        lines.append("#EXTINF:4.000000,")
        lines.append(f"4f0d44fa18c{i:06d}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _make_benign_discontinuity_playlist():
    # Many discontinuities but same path pattern (like ffzy sample)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6"]
    for i in range(60):
        if i % 5 == 0:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.append("#EXTINF:4.000000,")
        lines.append(f"seg_{i:05d}.ts?hash=abc{i}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def test_detects_injected_splice_block():
    text = _make_lz_style_playlist()
    base = "https://v.lzcdn31.com/20260720/8694_0055e89f/2000k/hls/mixed.m3u8"
    segments, comments, _ = parse_media_playlist(text, base)
    # add marker comment as detector would see
    blocks = _detect_splice_blocks(segments, ad_comments=["# ppvod-ad-injected v1"])
    assert blocks, "should detect splice block"
    b = blocks[0]
    assert b.start_index == 75
    assert b.end_index == 81
    assert 25.0 <= b.duration_sec <= 26.5
    assert b.score >= 80
    assert "ad_comment" in b.reason_codes
    assert "path_switch" in b.reason_codes
    assert "content_sequence_resumes" in b.reason_codes


def test_rewrite_removes_injected_block_and_keeps_sequence():
    text = _make_lz_style_playlist()
    # include marker comment in source
    text = text.replace("#EXT-X-DISCONTINUITY\n#EXTINF:4.000000,\n/20261003/84_9109598f",
                        "# ppvod-ad-injected v1\n#EXT-X-DISCONTINUITY\n#EXTINF:4.000000,\n/20261003/84_9109598f", 1)
    base = "https://v.lzcdn31.com/20260720/8694_0055e89f/2000k/hls/mixed.m3u8"
    out = rewrite_media_playlist(text, base, min_confidence="high")
    assert out["changed"] is True
    assert len(out["removed_splices"]) == 1
    pl = out["playlist"]
    assert "/20261003/84_9109598f/" not in pl
    assert "ppvod-ad-injected" not in pl.lower()
    # sequence should resume directly
    assert "4f0d44fa18c000074.ts" in pl
    assert "4f0d44fa18c000075.ts" in pl
    # removed block should not leave original ad segments
    assert "751808405d7000000.ts" not in pl
    # segments count reduced by 7
    assert out["removed_segment_count"] == 7
    assert out["kept_segment_count"] == 100


def test_benign_discontinuities_not_removed():
    text = _make_benign_discontinuity_playlist()
    base = "https://vip.ffzy-plays.com/20260727/56294_d46f8360/3000k/hls/mixed.m3u8"
    out = rewrite_media_playlist(text, base, min_confidence="high")
    assert out["changed"] is False
    assert out["removed_splices"] == []
    # playlist preserved
    assert out["playlist"].count("#EXTINF:") == 60
