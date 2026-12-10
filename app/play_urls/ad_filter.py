"""M3U8 插播广告检测与（可选）清洗。

设计目标：
- 检测优先、保守判定：只对高置信度“拼接插播广告”给出可清洗结果。
- 复用现有 play_urls.client 的 m3u8 拉取/解析能力（含 master->variant、重定向安全校验）。
- 不修改原始上游资源；清洗通过本地代理按需重写播放列表。

当前重点识别的模式（基于实测样例）：
- 媒体播放列表中出现 `#EXT-X-DISCONTINUITY` 包裹的短时长块
- 该块分片 URI 路径/目录与前后正文分片明显不同（如不同日期/不同ID目录）
- 正片分片序号在插播块后恢复连续
- 可选强信号：`#EXT-X-...` 注释中出现 `ad-injected`/`cum-injected` 等标记
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from . import client as dc

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "*/*",
}

_AD_COMMENT_RE = re.compile(r"(?:ad[-_ ]?injected|cum[-_ ]?injected|scte|adbreak)", re.IGNORECASE)
_SEG_NUM_RE = re.compile(r"(\d+)(?=\.ts(?:\?|$))", re.IGNORECASE)


@dataclass
class Segment:
    index: int
    duration: float
    uri: str
    abs_url: str
    discontinuity_before: bool = False
    cue_out: bool = False
    cue_in: bool = False
    raw_extinf: str = ""


@dataclass
class SpliceBlock:
    start_index: int
    end_index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    reason_codes: list[str] = field(default_factory=list)
    score: int = 0
    sample_uris: list[str] = field(default_factory=list)


def _norm_headers(headers: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        ks = str(k).strip()
        if not ks:
            continue
        out[ks] = str(v)
    return out


def _same_origin(url_a: str, url_b: str) -> bool:
    try:
        a = urlsplit(url_a)
        b = urlsplit(url_b)
        return (a.scheme, a.netloc) == (b.scheme, b.netloc)
    except Exception:
        return False


def _path_dir(url: str) -> str:
    try:
        p = urlsplit(url).path
    except Exception:
        p = ""
    if not p:
        return ""
    return p.rsplit("/", 1)[0] + "/"


def _path_sig(url: str) -> str:
    """用于比较分片路径模式：去掉末尾数字分片名，保留目录/前缀。"""
    try:
        p = urlsplit(url).path or ""
    except Exception:
        p = str(url or "")
    # 归一化常见分片文件名
    p = re.sub(r"/[^/]*?(\d+)(?=\.ts(?:/)?$)", "/<NUM>.ts", p)
    p = re.sub(r"/[^/]+\.ts$", "/<TS>", p)
    return p


def _extract_seg_num(url: str) -> int | None:
    try:
        p = urlsplit(url).path or url
    except Exception:
        p = str(url or "")
    m = _SEG_NUM_RE.search(p)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def _is_absolute_http(url: str) -> bool:
    try:
        s = urlsplit(str(url or ""))
        return s.scheme in ("http", "https") and bool(s.netloc)
    except Exception:
        return False



def _absolutize_uri(uri: str, base_url: str) -> str:
    u = (uri or '').strip()
    if not u:
        return u
    if _is_absolute_http(u):
        return u
    return urljoin(base_url, u)


_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')

def _absolutize_tag_uris(line: str, base_url: str) -> str:
    s = line or ''
    if 'URI="' not in s:
        return s
    def repl(m):
        return 'URI="' + _absolutize_uri(m.group(1), base_url) + '"'
    return _URI_ATTR_RE.sub(repl, s)
def parse_media_playlist(text: str, base_url: str) -> tuple[list[Segment], list[str], list[str]]:
    """解析媒体播放列表，返回 (segments, comments, raw_lines_for_debug)。"""
    lines = (text or "").splitlines()
    segments: list[Segment] = []
    comments: list[str] = []
    pending_dis = False
    pending_cue_out = False
    pending_cue_in = False
    pending_extinf = ""
    pending_dur = 0.0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            pending_extinf = line
            m = re.search(r"#EXTINF:([0-9.]+)", line)
            try:
                pending_dur = float(m.group(1)) if m else 0.0
            except Exception:
                pending_dur = 0.0
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            pending_dis = True
            continue
        if line.startswith("#EXT-X-CUE-OUT"):
            pending_cue_out = True
            continue
        if line.startswith("#EXT-X-CUE-IN"):
            pending_cue_in = True
            continue
        if line.startswith("#"):
            # 注释/标签也可能带广告标记
            if _AD_COMMENT_RE.search(line):
                comments.append(line)
            continue
        # URI line
        abs_url = urljoin(base_url, line)
        seg = Segment(
            index=len(segments),
            duration=max(0.0, float(pending_dur or 0.0)),
            uri=line,
            abs_url=abs_url,
            discontinuity_before=pending_dis,
            cue_out=pending_cue_out,
            cue_in=pending_cue_in,
            raw_extinf=pending_extinf,
        )
        segments.append(seg)
        pending_dis = False
        pending_cue_out = False
        pending_cue_in = False
        pending_extinf = ""
        pending_dur = 0.0
    return segments, comments, []


def _segment_start_times(segments: list[Segment]) -> list[float]:
    out = []
    t = 0.0
    for s in segments:
        out.append(t)
        t += float(s.duration or 0.0)
    return out


def _detect_splice_blocks(segments: list[Segment], *, ad_comments: list[str]) -> list[SpliceBlock]:
    if len(segments) < 6:
        return []
    starts = _segment_start_times(segments)
    total = sum(s.duration for s in segments)
    disc_indices = [i for i, s in enumerate(segments) if s.discontinuity_before]
    if not disc_indices:
        return []

    blocks: list[tuple[int, int]] = []
    # Pair discontinuities as [start, end) blocks when the next discontinuity appears soon after.
    i = 0
    while i < len(disc_indices):
        a = disc_indices[i]
        b = None
        # find a plausible closing discontinuity
        for j in range(i + 1, len(disc_indices)):
            cand = disc_indices[j]
            seg_count = cand - a
            dur = sum(s.duration for s in segments[a:cand])
            # heuristic: ad splices are usually short and nearby
            if 1 <= seg_count <= 40 and 3.0 <= dur <= 180.0:
                b = cand
                i = j  # continue scanning from closing marker (could also be next opening)
                break
            # if too far, stop looking for this opening
            if seg_count > 60 or dur > 240:
                break
        if b is not None:
            blocks.append((a, b))
            continue
        i += 1

    # Fallback: single discontinuity followed by a short run that clearly switches path and returns
    if not blocks:
        for idx_pos, a in enumerate(disc_indices):
            # determine end at next discontinuity or small window
            next_disc = disc_indices[idx_pos + 1] if idx_pos + 1 < len(disc_indices) else min(len(segments), a + 12)
            b = next_disc
            if b > a:
                blocks.append((a, b))

    # Deduplicate overlapping blocks, keep smallest/high-signal ones later via scoring
    uniq = []
    seen = set()
    for a, b in blocks:
        key = (a, b)
        if key in seen or a >= b:
            continue
        seen.add(key)
        uniq.append((a, b))

    results: list[SpliceBlock] = []
    for a, b in uniq:
        block = segments[a:b]
        if not block:
            continue
        dur = sum(s.duration for s in block)
        start_sec = starts[a]
        end_sec = start_sec + dur
        reasons: list[str] = []
        score = 0

        # base: discontinuity-bounded block
        reasons.append("discontinuity_block")
        score += 20

        # strong signal: explicit ad marker comments in playlist
        if ad_comments:
            reasons.append("ad_comment")
            score += 50

        # compare path signatures before/inside/after
        prev_seg = segments[a - 1] if a - 1 >= 0 else None
        next_seg = segments[b] if b < len(segments) else None
        prev_sig = _path_sig(prev_seg.abs_url) if prev_seg else ""
        next_sig = _path_sig(next_seg.abs_url) if next_seg else ""
        block_sigs = [_path_sig(s.abs_url) for s in block]
        common_block_sig = max(set(block_sigs), key=block_sigs.count) if block_sigs else ""
        block_sig_ratio = (block_sigs.count(common_block_sig) / len(block_sigs)) if block_sigs else 0.0

        if prev_sig and common_block_sig and common_block_sig != prev_sig:
            reasons.append("path_switch")
            score += 20
        if next_sig and common_block_sig and common_block_sig != next_sig:
            reasons.append("path_switch_back")
            score += 10
        if prev_sig and next_sig and prev_sig == next_sig and common_block_sig and common_block_sig != prev_sig:
            reasons.append("surrounded_by_same_content")
            score += 15
        if block_sig_ratio >= 0.8 and len(block) >= 2:
            reasons.append("coherent_splice_block")
            score += 5

        # sequence continuity clue (common in lzcdn sample: ...074.ts + injected block + 075.ts ...)
        prev_num = _extract_seg_num(prev_seg.abs_url) if prev_seg else None
        next_num = _extract_seg_num(next_seg.abs_url) if next_seg else None
        if prev_num is not None and next_num is not None and next_num == prev_num + 1:
            reasons.append("content_sequence_resumes")
            score += 10

        # short/mid-roll splice clue
        if 5.0 <= dur <= 120.0:
            reasons.append("short_splice_duration")
            score += 10
        if total > 0:
            pos_ratio = start_sec / total
            if 0.05 <= pos_ratio <= 0.95:
                reasons.append("mid_roll_position")
                score += 5

        # domain/origin switch (strong when different host)
        prev_host = urlsplit(prev_seg.abs_url).netloc if prev_seg else ""
        next_host = urlsplit(next_seg.abs_url).netloc if next_seg else ""
        block_hosts = [urlsplit(s.abs_url).netloc for s in block]
        common_host = max(set(block_hosts), key=block_hosts.count) if block_hosts else ""
        if prev_host and common_host and common_host != prev_host:
            reasons.append("host_switch")
            score += 15
        if next_host and common_host and common_host == next_host and prev_host == next_host:
            reasons.append("host_returns")
            score += 5

        # avoid false positives: opening/ending tiny discontinuity with no path switch
        if ("path_switch" not in reasons and "path_switch_back" not in reasons
                and "ad_comment" not in reasons and "host_switch" not in reasons):
            # weak only
            score = min(score, 25)

        # cap and collect
        sample_uris = [s.uri for s in block[:3]]
        results.append(SpliceBlock(
            start_index=a,
            end_index=b - 1,
            start_sec=round(start_sec, 3),
            end_sec=round(end_sec, 3),
            duration_sec=round(dur, 3),
            reason_codes=sorted(set(reasons)),
            score=score,
            sample_uris=sample_uris,
        ))

    # keep only meaningful candidates
    filtered = [r for r in results if r.score >= 30]
    filtered.sort(key=lambda x: (x.start_index, x.end_index))
    return filtered


def _confidence_from_score(score: int) -> str:
    if score >= 80:
        return "high"
    if score >= 50:
        return "medium"
    return "low"


async def _fetch_playlist_text(client: httpx.AsyncClient, url: str, headers: dict[str, str],
                               timeout: float) -> tuple[str | None, int | None, str | None]:
    text, status, complete = await dc._fetch_playlist_text(
        client, url, headers, timeout, limit=max(dc._M3U8_META_LIMIT, 256 * 1024))
    if text is None:
        return None, status, "fetch_failed"
    # For detection we prefer full text; but still return partial when parser can work.
    if not complete:
        # try a larger fetch once by direct GET if needed
        try:
            resp = await client.get(url, headers={k: v for k, v in headers.items() if k.lower() != "range"},
                                    timeout=timeout)
            if resp.status_code < 400:
                body = resp.text
                if "#EXTM3U" in body[:4096]:
                    return body, resp.status_code, None
        except Exception:
            pass
    return text, status, None


async def inspect_m3u8_ad(url: str, *, headers: dict | None = None, timeout: float = 12.0,
                          depth: int = 0) -> dict[str, Any]:
    """检测 m3u8 是否存在高置信度插播广告块。返回 JSON-serializable dict。"""
    headers = _norm_headers(headers)
    if not _is_absolute_http(url):
        return {
            "ok": False, "url": url, "error": "invalid_url", "detected": False,
            "confidence": "low", "score": 0, "reason_codes": [], "splices": [],
        }
    if not await dc._is_public_http_url(url):
        return {
            "ok": False, "url": url, "error": "non_public_url", "detected": False,
            "confidence": "low", "score": 0, "reason_codes": [], "splices": [],
        }

    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                 headers=DEFAULT_HEADERS) as client:
        text, status, err = await _fetch_playlist_text(client, url, headers, timeout)
        if not text:
            return {
                "ok": False, "url": url, "status": status, "error": err or "fetch_failed",
                "detected": False, "confidence": "low", "score": 0,
                "reason_codes": [], "splices": [],
            }

        # master playlist -> inspect chosen variant (highest resolution/bandwidth)
        if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
            variant = dc._pick_variant(text, url)
            if not variant or not variant.get("url"):
                return {
                    "ok": True, "url": url, "status": status, "detected": False,
                    "confidence": "low", "score": 0, "reason_codes": ["master_no_variant"],
                    "splices": [], "playlist_kind": "master",
                }
            variant_url = variant["url"]
            if not await dc._is_public_http_url(variant_url):
                return {
                    "ok": False, "url": url, "error": "variant_non_public", "detected": False,
                    "confidence": "low", "score": 0, "reason_codes": [], "splices": [],
                }
            vtext, vstatus, verr = await _fetch_playlist_text(client, variant_url, headers, timeout)
            if not vtext:
                return {
                    "ok": False, "url": url, "variant_url": variant_url, "status": vstatus,
                    "error": verr or "variant_fetch_failed", "detected": False,
                    "confidence": "low", "score": 0, "reason_codes": [], "splices": [],
                    "playlist_kind": "master",
                }
            media_text = vtext
            media_url = variant_url
            playlist_kind = "master+media"
        else:
            media_text = text
            media_url = url
            playlist_kind = "media"

        segments, comments, _ = parse_media_playlist(media_text, media_url)
        ad_comments = [c for c in comments if _AD_COMMENT_RE.search(c)]
        # also scan raw lines for marker comments not captured as comments list entries
        for line in media_text.splitlines():
            s = line.strip()
            if s.startswith('#') and _AD_COMMENT_RE.search(s):
                ad_comments.append(s)
        ad_comments = list(dict.fromkeys(ad_comments))

        splices = _detect_splice_blocks(segments, ad_comments=ad_comments)
        score = max((s.score for s in splices), default=0)
        # if we saw explicit ad marker comment but parser didn't isolate a block, still report medium
        reason_codes: list[str] = []
        for s in splices:
            reason_codes.extend(s.reason_codes)
        if ad_comments and not splices:
            score = max(score, 60)
            reason_codes.append("ad_comment_unparsed")
        reason_codes = sorted(set(reason_codes))
        confidence = _confidence_from_score(score)
        detected = score >= 50 and (bool(splices) or bool(ad_comments))

        total_duration = round(sum(s.duration for s in segments), 3)
        result = {
            "ok": True,
            "url": url,
            "variant_url": media_url if media_url != url else None,
            "playlist_kind": playlist_kind,
            "status": status,
            "detected": bool(detected),
            "confidence": confidence,
            "score": score,
            "reason_codes": reason_codes,
            "ad_markers": ad_comments[:5],
            "splices": [
                {
                    "start_index": s.start_index,
                    "end_index": s.end_index,
                    "start_sec": s.start_sec,
                    "end_sec": s.end_sec,
                    "duration_sec": s.duration_sec,
                    "score": s.score,
                    "confidence": _confidence_from_score(s.score),
                    "reason_codes": s.reason_codes,
                    "sample_uris": s.sample_uris,
                }
                for s in splices
            ],
            "segments": len(segments),
            "discontinuities": sum(1 for s in segments if s.discontinuity_before),
            "total_duration_sec": total_duration,
            "checked_ms": int((time.monotonic() - t0) * 1000),
        }
        return result


def _should_remove_block(block: SpliceBlock, *, min_confidence: str = "high") -> bool:
    conf = _confidence_from_score(block.score)
    order = {"low": 0, "medium": 1, "high": 2}
    if order[conf] < order[min_confidence]:
        return False
    # Safety: require actual splice-like evidence beyond bare discontinuity.
    reasons = set(block.reason_codes)
    strong = bool({"ad_comment", "path_switch", "host_switch"} & reasons)
    supportive = bool({"content_sequence_resumes", "surrounded_by_same_content", "path_switch_back", "host_returns"} & reasons)
    return strong and (supportive or "short_splice_duration" in reasons or "ad_comment" in reasons)


def rewrite_media_playlist(text: str, base_url: str, *, min_confidence: str = "high") -> dict[str, Any]:
    """重写媒体播放列表，移除高置信度插播块。返回 {playlist, removed_splices, kept_splices, ...}."""
    lines = (text or "").splitlines()
    segments, comments, _ = parse_media_playlist(text, base_url)
    ad_comments = [c for c in comments if _AD_COMMENT_RE.search(c)]
    for line in lines:
        s = line.strip()
        if s.startswith('#') and _AD_COMMENT_RE.search(s):
            ad_comments.append(s)
    ad_comments = list(dict.fromkeys(ad_comments))
    blocks = _detect_splice_blocks(segments, ad_comments=ad_comments)
    remove_ranges: list[tuple[int, int, SpliceBlock]] = []
    kept = []
    for b in blocks:
        if _should_remove_block(b, min_confidence=min_confidence):
            remove_ranges.append((b.start_index, b.end_index, b))
        else:
            kept.append(b)

    # Build a set of segment indexes to remove
    remove_idx = set()
    for a, b, _blk in remove_ranges:
        for i in range(a, b + 1):
            remove_idx.add(i)

    if not remove_idx:
        return {
            "changed": False,
            "playlist": text if text.endswith("\n") else text + "\n",
            "removed_splices": [],
            "kept_splices": [b.__dict__ for b in blocks],
            "ad_markers": ad_comments[:5],
        }

    # Reconstruct by walking original lines and tracking segment boundaries.
    out: list[str] = []
    seg_idx = -1
    i = 0
    # We need to skip EXTINF (+ optional related tags already handled) + URI for removed segs.
    # Also skip DISCONTINUITY markers that only served the removed block boundary.
    # Simpler approach: parse into structured tokens.
    # Tokenize playlist into items: tags/comments and segment records (extinf+uri pair).
    tokens: list[dict[str, Any]] = []
    cur_tags: list[str] = []
    for raw in lines:
        line = raw.rstrip("\n")
        s = line.strip()
        if not s:
            continue
        if s.startswith('#EXTINF:'):
            cur_tags.append(line)
            # next non-tag line should be URI; handled when URI arrives
            tokens.append({"type": "extinf", "line": line, "tags": list(cur_tags[:-1]), "extinf": line})
            cur_tags = cur_tags[:-1]  # extinf stored separately
            continue
        if s.startswith('#'):
            # Keep EXT-X-ENDLIST and global headers; discontinuity/cue handled as tags before segment
            if s.startswith('#EXT-X-ENDLIST'):
                tokens.append({"type": "endlist", "line": line})
            else:
                cur_tags.append(line)
            continue
        # URI line: attach pending tags + extinf
        extinf_line = None
        pre_tags = []
        # pull extinf from cur_tags if present (shouldn't happen with above logic)
        filtered_tags = []
        for t in cur_tags:
            if t.strip().startswith('#EXTINF:') and extinf_line is None:
                extinf_line = t
            else:
                filtered_tags.append(t)
        cur_tags = []
        tokens.append({"type": "segment", "uri": line, "extinf": extinf_line, "tags": filtered_tags})

    # But the tokenization above lost association for extinf; rebuild more carefully.
    tokens2: list[dict[str, Any]] = []
    pending_tags: list[str] = []
    pending_extinf: str | None = None
    for raw in lines:
        line = raw.rstrip("\n")
        s = line.strip()
        if not s:
            continue
        if s.startswith('#EXTINF:'):
            pending_extinf = line
            continue
        if s.startswith('#'):
            # If we have a pending extinf, tags after extinf but before URI are rare; treat as pre-uri tags
            pending_tags.append(line)
            continue
        # URI
        tokens2.append({
            "type": "segment",
            "uri": line,
            "extinf": pending_extinf,
            "tags": list(pending_tags),
        })
        pending_tags = []
        pending_extinf = None
    # Collect trailing tags (e.g. ENDLIST)
    trailing_tags = list(pending_tags)

    # Emit header tags from original until first EXTINF/URI
    header_emitted = False
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if s.startswith('#EXTINF:') or (not s.startswith('#') and header_emitted is False and False):
            break
        if not s.startswith('#'):
            # first URI before any extinf? unlikely
            break
        # Stop before segment-associated tags appear after we started segments; easier detect by scanning
        if s.startswith('#EXT-X-DISCONTINUITY') or s.startswith('#EXT-X-CUE'):
            # could be header-ish in rare cases; but safer to treat as segment-associated when segments exist
            # we'll include only true header lines
            pass
        # detect first segment boundary
        # We'll rebuild from scratch using segments/tokens2.
        break

    # Rebuild cleanly
    out_lines: list[str] = []
    # copy header lines (before first EXTINF)
    for raw in lines:
        s = raw.strip()
        if s.startswith('#EXTINF:'):
            break
        if s == '#EXT-X-ENDLIST':
            continue
        if s.startswith('#EXT-X-DISCONTINUITY') or s.startswith('#EXT-X-CUE-'):
            # segment-level tag before first extinf (unlikely) skip from header
            continue
        if s:
            out_lines.append(s)

    # Ensure M3U header present
    if not out_lines or out_lines[0] != '#EXTM3U':
        out_lines.insert(0, '#EXTM3U')

    kept_count = 0
    removed_count = 0
    removed_duration = 0.0
    for idx, tok in enumerate(tokens2):
        if idx in remove_idx:
            removed_count += 1
            # try get duration
            if tok.get('extinf'):
                m = re.search(r'#EXTINF:([0-9.]+)', tok['extinf'])
                if m:
                    try:
                        removed_duration += float(m.group(1))
                    except Exception:
                        pass
            continue
        # keep segment; but drop dangling discontinuity tags that were only marking removed block
        tags = [t for t in (tok.get('tags') or []) if not _is_ad_marker_comment(t)]
        # Avoid emitting a discontinuity at very start of media sequence unless original had it meaningfully
        if kept_count == 0:
            tags = [t for t in tags if not t.strip().startswith('#EXT-X-DISCONTINUITY')]
        # Also avoid duplicate discontinuity if previous emitted line already is one
        cleaned_tags = []
        for t in tags:
            ts = t.strip()
            if ts.startswith('#EXT-X-DISCONTINUITY') and out_lines and out_lines[-1].strip() == '#EXT-X-DISCONTINUITY':
                continue
            cleaned_tags.append(t)
        for t in cleaned_tags:
            out_lines.append(_absolutize_tag_uris(t, base_url))
        if tok.get('extinf'):
            out_lines.append(tok['extinf'])
        out_lines.append(_absolutize_uri(tok['uri'], base_url))
        kept_count += 1

    # Append ENDLIST if present originally
    had_end = any(raw.strip() == '#EXT-X-ENDLIST' for raw in lines)
    if had_end:
        out_lines.append('#EXT-X-ENDLIST')

    removed_splices = []
    for a, b, blk in remove_ranges:
        removed_splices.append({
            "start_index": a,
            "end_index": b,
            "start_sec": blk.start_sec,
            "end_sec": blk.end_sec,
            "duration_sec": blk.duration_sec,
            "score": blk.score,
            "confidence": _confidence_from_score(blk.score),
            "reason_codes": blk.reason_codes,
        })

    return {
        "changed": True,
        "playlist": "\n".join(out_lines) + "\n",
        "removed_splices": removed_splices,
        "kept_splices": [blk.__dict__ for blk in kept],
        "ad_markers": ad_comments[:5],
        "removed_segment_count": removed_count,
        "kept_segment_count": kept_count,
        "removed_duration_sec": round(removed_duration, 3),
    }


def _is_ad_marker_comment(line: str) -> bool:
    s = (line or '').strip()
    return s.startswith('#') and bool(_AD_COMMENT_RE.search(s))


async def rewrite_m3u8_text(url: str, *, headers: dict | None = None, timeout: float = 12.0,
                            min_confidence: str = "high") -> dict[str, Any]:
    """拉取 m3u8 并返回清洗后的文本（若是 master 则返回改写后的 master/或指向清洗 variant 的说明）。

    为简化客户端兼容性：
    - 若输入是媒体播放列表：直接返回清洗后的媒体列表。
    - 若输入是 master：选择最高分辨率 variant，清洗该 variant，并返回一个仅包含该 variant 的 master
      （避免客户端切换到未清洗 variant）。
    """
    headers = _norm_headers(headers)
    if not _is_absolute_http(url) or not await dc._is_public_http_url(url):
        return {"ok": False, "error": "invalid_or_non_public_url"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                 headers=DEFAULT_HEADERS) as client:
        text, status, err = await _fetch_playlist_text(client, url, headers, timeout)
        if not text:
            return {"ok": False, "error": err or "fetch_failed", "status": status}

        if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
            variant = dc._pick_variant(text, url)
            if not variant or not variant.get('url'):
                return {"ok": False, "error": "master_no_variant", "status": status}
            variant_url = variant['url']
            vtext, vstatus, verr = await _fetch_playlist_text(client, variant_url, headers, timeout)
            if not vtext:
                return {"ok": False, "error": verr or "variant_fetch_failed", "status": vstatus}
            rew = rewrite_media_playlist(vtext, variant_url, min_confidence=min_confidence)
            # return a master pointing to this same endpoint is handled by proxy route; here return media playlist
            return {
                "ok": True,
                "kind": "master",
                "variant_url": variant_url,
                "media_playlist": rew["playlist"],
                "changed": rew["changed"],
                "removed_splices": rew["removed_splices"],
                "kept_splices": rew.get("kept_splices", []),
                "removed_duration_sec": rew.get("removed_duration_sec", 0.0),
                "ad_markers": rew.get("ad_markers", []),
            }

        rew = rewrite_media_playlist(text, url, min_confidence=min_confidence)
        return {
            "ok": True,
            "kind": "media",
            "variant_url": url,
            "media_playlist": rew["playlist"],
            "changed": rew["changed"],
            "removed_splices": rew["removed_splices"],
            "kept_splices": rew.get("kept_splices", []),
            "removed_duration_sec": rew.get("removed_duration_sec", 0.0),
            "ad_markers": rew.get("ad_markers", []),
        }
