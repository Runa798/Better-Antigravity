#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compute live per-conversation token throughput and recent cache hit rate
for agy-powerline's native exec widget.

Reads the JSON payload piped on stdin by agy-powerline ("payload": true),
locates the current conversation's local SQLite DB via conversation_id /
session_id / transcript_path, and prints a single concise status line segment:
  - Token rate: last 1 step / last 10 steps weighted pure generation speed (t/s)
  - Cache hit rate: last 5 steps weighted prompt cache hit ratio (%)

Never modifies any database, never raises unhandled errors, and outputs nothing
before the first model step completes so the widget hides cleanly.
"""

import os
import re
import sys

_DEFAULT_CONVERSATIONS_DIR = os.path.join(
    os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversations"
)
CONVERSATIONS_DIR = os.environ.get("AGY_CONVERSATIONS_DIR", _DEFAULT_CONVERSATIONS_DIR)
MIN_STREAM_S = 0.25
MAX_PLAUSIBLE_TPS = 1000.0
RATE_WINDOW = 10
CACHE_WINDOW = 5
UUID_RE = re.compile(r"^[0-9a-fA-F-]+$")
TRANSCRIPT_ID_RE = re.compile(r"/brain/([0-9a-fA-F-]{8,64})/")
_STEPS_SQL = (
    "SELECT metadata FROM steps "
    "WHERE step_type = 15 AND metadata IS NOT NULL "
    "ORDER BY idx DESC LIMIT 30"
)


def _expand_base_dir(raw_path: str) -> str:
    """Expand ~ and strip trailing separators without collapsing symlink/.. segments."""
    expanded = os.path.expanduser(raw_path)
    seps = os.sep + (os.altsep or "")
    drive, tail = os.path.splitdrive(expanded)
    stripped_tail = tail.rstrip(seps)
    if not stripped_tail and tail:
        return drive + tail[0]
    return drive + stripped_tail


def resolve_conversations_dir() -> str:
    """Resolve the read-only conversations directory from env or defaults."""
    env_dir = os.environ.get("AGY_CONVERSATIONS_DIR", "").strip()
    if env_dir:
        return env_dir
    if CONVERSATIONS_DIR != _DEFAULT_CONVERSATIONS_DIR:
        return CONVERSATIONS_DIR
    better_gemini_home = os.environ.get("BETTER_AGY_GEMINI_HOME", "").strip()
    if better_gemini_home:
        base = _expand_base_dir(better_gemini_home)
        return os.path.join(base, ".gemini", "antigravity-cli", "conversations")
    legacy_gemini_home = os.environ.get("GEMINI_HOME", "").strip()
    if legacy_gemini_home:
        base = _expand_base_dir(legacy_gemini_home)
        if os.path.basename(base) == ".gemini" or (
            not os.path.exists(os.path.join(base, ".gemini"))
            and os.path.exists(os.path.join(base, "antigravity-cli"))
        ):
            return os.path.join(base, "antigravity-cli", "conversations")
        return os.path.join(base, ".gemini", "antigravity-cli", "conversations")
    return os.path.join(
        os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversations"
    )


def _is_zh_output() -> bool:
    explicit = os.environ.get("BETTER_AGY_LANG", "").strip().lower()
    if explicit and explicit != "auto":
        return explicit.startswith("zh")
    cfg_path = os.path.join(
        os.path.dirname(os.path.realpath(__file__)), "statusline.config.json"
    )
    try:
        import json

        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if isinstance(cfg, dict):
            raw_lang = cfg.get("language")
            lang = raw_lang.strip().lower() if isinstance(raw_lang, str) else ""
            if lang and lang != "auto":
                return lang.startswith("zh")
    except (OSError, ValueError):
        pass
    env_locale = (
        os.environ.get("LC_ALL", "").strip() or os.environ.get("LANG", "").strip()
    ).lower()
    return env_locale.startswith("zh")


def decode_pb(buf: bytes) -> dict:
    """Minimal protobuf wire decoder returning {field_num: [values...]}."""
    fields = {}
    i = 0
    n = len(buf)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return fields
        fnum = tag >> 3
        wt = tag & 7
        if fnum < 1:
            return fields
        if wt == 0:
            val = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return fields
            fields.setdefault(fnum, []).append(val)
        elif wt == 2:
            ln = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return fields
            if i + ln > n:
                return fields
            fields.setdefault(fnum, []).append(buf[i : i + ln])
            i += ln
        elif wt == 1:
            if i + 8 > n:
                return fields
            i += 8
        elif wt == 5:
            if i + 4 > n:
                return fields
            i += 4
        else:
            return fields
    return fields


def first_bytes(fields: dict, key: int):
    vals = fields.get(key)
    if vals and isinstance(vals[0], (bytes, bytearray)):
        return vals[0]
    return None


def first_int(fields: dict, key: int) -> int:
    vals = fields.get(key)
    if vals and isinstance(vals[0], int):
        return vals[0]
    return 0


def parse_timestamp(raw) -> float | None:
    if not raw:
        return None
    d = decode_pb(raw)
    sec = first_int(d, 1)
    if sec <= 0:
        return None
    nsec = first_int(d, 2)
    return sec + nsec / 1e9


def extract_conversation_id(payload: dict) -> str | None:
    for key in ("conversation_id", "session_id"):
        val = payload.get(key)
        if isinstance(val, str):
            val = val.strip()
            if val and UUID_RE.fullmatch(val):
                return val
    tpath = payload.get("transcript_path")
    if isinstance(tpath, str):
        m = TRANSCRIPT_ID_RE.search(tpath.replace("\\", "/"))
        if m and UUID_RE.fullmatch(m.group(1)):
            return m.group(1)
    return None


def query_recent_steps(db_path: str) -> list[bytes]:
    import sqlite3
    from urllib.parse import quote

    uri_path = quote(str(db_path), safe="/:")
    for query_suffix in ("mode=ro", "mode=ro&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(
                f"file:{uri_path}?{query_suffix}", uri=True, timeout=0.1
            )
            rows = conn.execute(_STEPS_SQL).fetchall()
            return [r[0] for r in rows if isinstance(r[0], (bytes, bytearray))]
        except sqlite3.Error:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return []


def compute_metrics(payload: dict) -> tuple[str | None, str | None]:
    rate_steps = []   # (output_tokens, duration_s), newest first
    cache_steps = []  # (cache_read, total_input), newest first
    seen_ids = set()

    conv_dir = resolve_conversations_dir()
    cid = extract_conversation_id(payload)
    if cid:
        db_path = os.path.join(conv_dir, f"{cid}.db")
        if os.path.isfile(db_path):
            for meta in query_recent_steps(db_path):
                if len(rate_steps) >= RATE_WINDOW and len(cache_steps) >= CACHE_WINDOW:
                    break
                d = decode_pb(meta)
                usage_raw = first_bytes(d, 9)
                if not usage_raw:
                    continue
                u = decode_pb(usage_raw)
                rid = first_bytes(u, 7)
                if rid:
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)

                inp = first_int(u, 2)
                out = first_int(u, 3)
                cw = first_int(u, 4)
                cr = first_int(u, 5)

                if len(cache_steps) < CACHE_WINDOW:
                    tot_in = inp + cr + cw
                    if tot_in > 0:
                        cache_steps.append((cr, tot_in))

                if len(rate_steps) < RATE_WINDOW and out > 0:
                    t1 = parse_timestamp(first_bytes(d, 1))
                    t6 = parse_timestamp(first_bytes(d, 6))
                    t7 = parse_timestamp(first_bytes(d, 7))
                    t8 = parse_timestamp(first_bytes(d, 8))
                    gen = (
                        (t7 - t6)
                        if (t6 is not None and t7 is not None and t7 > t6)
                        else None
                    )
                    end_t = t8 if t8 is not None else t7
                    tot = (
                        (end_t - t1)
                        if (t1 is not None and end_t is not None and end_t > t1)
                        else None
                    )

                    # Use pure streaming time for genuine streams; fall back to
                    # full step time when a buffered single-chunk reply collapses t7-t6.
                    if (
                        gen is not None
                        and gen >= MIN_STREAM_S
                        and (out / gen) <= MAX_PLAUSIBLE_TPS
                    ):
                        dur = gen
                    elif tot is not None and tot > 0:
                        dur = tot
                    else:
                        dur = None

                    if dur is not None and dur > 0:
                        rate_steps.append((out, dur))

    rate_str = None
    if rate_steps:
        r1 = round(rate_steps[0][0] / rate_steps[0][1])
        sum_out = sum(o for o, _ in rate_steps)
        sum_dur = sum(d for _, d in rate_steps)
        r10 = round(sum_out / sum_dur) if sum_dur > 0 else r1
        rate_str = f"{r1}/{r10} t/s"

    cache_str = None
    if cache_steps:
        sum_cr = sum(cr for cr, _ in cache_steps)
        sum_in = sum(tot for _, tot in cache_steps)
        if sum_in > 0:
            cache_str = f"{round(sum_cr * 100 / sum_in)}%"
    else:
        cw_obj = payload.get("context_window")
        usage = cw_obj.get("current_usage") if isinstance(cw_obj, dict) else None
        if isinstance(usage, dict):
            inp = usage.get("input_tokens") or 0
            cr = usage.get("cache_read_input_tokens") or 0
            cw = usage.get("cache_creation_input_tokens") or 0
            if all(isinstance(v, (int, float)) and v >= 0 for v in (inp, cr, cw)):
                tot_in = inp + cr + cw
                if tot_in > 0:
                    cache_str = f"{round(cr * 100 / tot_in)}%"

    return rate_str, cache_str


def main() -> int:
    try:
        raw = sys.stdin.read().lstrip("\ufeff").strip()
        if not raw:
            return 0
        import json

        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        rate_str, cache_str = compute_metrics(payload)
        width = payload.get("terminal_width")
        compact = isinstance(width, (int, float)) and 0 < width < 95
        parts = []
        if rate_str:
            parts.append(rate_str if compact else f"⚡ {rate_str}")
        if cache_str:
            cache_word = "缓存" if _is_zh_output() else "Cache"
            parts.append(f"{cache_word} {cache_str}" if compact else f"🎯 {cache_word}: {cache_str}")
        if parts:
            sys.stdout.write(" · ".join(parts) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
