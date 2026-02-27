#!/usr/bin/env python3
"""
SmallTV Immich Sync
Pulls photos/videos from the "SmallTV" Immich album,
resizes images to 240x240 and converts videos to GIFs,
then pushes them to the GeekMagic SmallTV Ultra display.

When the album has more content than fits on the device,
it divides everything into batches and rotates through them
on a timer — so every photo/video eventually gets shown.

Usage:
  IMMICH_API_KEY=your_key_here python3 sync.py
"""

import os
import sys
import json
import shutil
import tempfile
import subprocess
import datetime
from pathlib import Path
from PIL import Image, ImageOps
import requests

# ── Config ────────────────────────────────────────────────────────────────────
IMMICH_URL           = "http://192.168.10.207:2283"
DISPLAY_URL          = "http://192.168.10.190"
ALBUM_NAME           = "SmallTV"
IMAGE_INTERVAL       = 5    # seconds between photos on display
MAX_GIF_SECS         = 5    # max seconds to extract from each video
GIF_FPS              = 8    # frames per second for animated GIFs
MAX_GIF_KB           = 400  # if GIF exceeds this, re-encode smaller
RESERVE_KB           = 80   # free space buffer to always leave on device
BATCH_ROTATE_MINUTES = 30   # how long to show each batch before rotating
MAX_ASSETS           = 500  # sanity cap on album size

CACHE_DIR     = Path.home() / ".smalltv" / "cache"
MANIFEST_FILE = Path.home() / ".smalltv" / "manifest.json"

# ── Immich helpers ─────────────────────────────────────────────────────────────

def immich_headers():
    key = os.environ.get("IMMICH_API_KEY", "").strip()
    if not key:
        sys.exit("ERROR: Set the IMMICH_API_KEY environment variable before running.\n"
                 "  Get one at: http://192.168.10.207:2283 → Account Settings → API Keys")
    return {"x-api-key": key}

def find_album(name):
    r = requests.get(f"{IMMICH_URL}/api/albums", headers=immich_headers(), timeout=10)
    r.raise_for_status()
    for album in r.json():
        if album["albumName"] == name:
            return album["id"]
    sys.exit(f"ERROR: No album named '{name}' found in Immich.")

def get_assets(album_id):
    r = requests.get(f"{IMMICH_URL}/api/albums/{album_id}",
                     headers=immich_headers(), timeout=10)
    r.raise_for_status()
    return r.json()["assets"]

def download_asset(asset_id, dest_path):
    r = requests.get(f"{IMMICH_URL}/api/assets/{asset_id}/original",
                     headers=immich_headers(), stream=True, timeout=120)
    r.raise_for_status()
    with open(dest_path, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)

# ── Image/video processing ────────────────────────────────────────────────────

def process_image(src, dst):
    with Image.open(src) as img:
        img = ImageOps.exif_transpose(img)  # apply EXIF rotation before cropping
        img = img.convert("RGB")
        img = ImageOps.fit(img, (240, 240), Image.LANCZOS)
        img.save(dst, "JPEG", quality=82, optimize=True)

def process_video(src, dst):
    palette_path = dst.with_suffix(".png")
    try:
        subprocess.run([
            "ffmpeg", "-y", "-i", str(src), "-t", str(MAX_GIF_SECS),
            "-vf", (f"fps={GIF_FPS},scale=240:240:force_original_aspect_ratio=increase,"
                   f"crop=240:240,palettegen=max_colors=64"),
            str(palette_path)
        ], check=True, capture_output=True)
        subprocess.run([
            "ffmpeg", "-y", "-i", str(src), "-i", str(palette_path),
            "-t", str(MAX_GIF_SECS),
            "-lavfi", (f"fps={GIF_FPS},scale=240:240:force_original_aspect_ratio=increase,"
                      f"crop=240:240 [x];[x][1:v] paletteuse=dither=bayer:bayer_scale=5"),
            str(dst)
        ], check=True, capture_output=True)
    finally:
        palette_path.unlink(missing_ok=True)

    if shutil.which("gifsicle"):
        subprocess.run(["gifsicle", "-O3", "--colors", "64", "-o", str(dst), str(dst)],
                       capture_output=True)

    # If still too large, re-encode at reduced quality
    if dst.stat().st_size > MAX_GIF_KB * 1024:
        reduced_fps  = max(4, GIF_FPS // 2)
        reduced_secs = max(2, MAX_GIF_SECS // 2)
        palette_path = dst.with_suffix(".png")
        try:
            subprocess.run([
                "ffmpeg", "-y", "-i", str(src), "-t", str(reduced_secs),
                "-vf", (f"fps={reduced_fps},scale=240:240:force_original_aspect_ratio=increase,"
                        f"crop=240:240,palettegen=max_colors=32"),
                str(palette_path)
            ], check=True, capture_output=True)
            subprocess.run([
                "ffmpeg", "-y", "-i", str(src), "-i", str(palette_path),
                "-t", str(reduced_secs),
                "-lavfi", (f"fps={reduced_fps},scale=240:240:force_original_aspect_ratio=increase,"
                           f"crop=240:240 [x];[x][1:v] paletteuse=dither=bayer:bayer_scale=5"),
                str(dst)
            ], check=True, capture_output=True)
        finally:
            palette_path.unlink(missing_ok=True)
        if shutil.which("gifsicle"):
            subprocess.run(["gifsicle", "-O3", "--colors", "32", "-o", str(dst), str(dst)],
                           capture_output=True)

# ── Display helpers ───────────────────────────────────────────────────────────

def clear_device():
    requests.get(f"{DISPLAY_URL}/set?clear=image", timeout=10).raise_for_status()

def free_bytes():
    try:
        return requests.get(f"{DISPLAY_URL}/space.json", timeout=5).json().get("free", 0)
    except Exception:
        return None

def upload_file(local_path, remote_name, timeout=60):
    with open(local_path, "rb") as f:
        requests.post(
            f"{DISPLAY_URL}/doUpload?dir=/image/",
            files={"file": (remote_name, f)},
            timeout=timeout
        ).raise_for_status()

def set_album_mode():
    requests.get(f"{DISPLAY_URL}/set?theme=3", timeout=5)
    requests.get(f"{DISPLAY_URL}/set?i_i={IMAGE_INTERVAL}&autoplay=1", timeout=5)

# ── Manifest ──────────────────────────────────────────────────────────────────

def load_manifest():
    if MANIFEST_FILE.exists():
        data = json.loads(MANIFEST_FILE.read_text())
        # Migrate old format (plain list of IDs)
        if isinstance(data, list):
            return {"asset_ids": data, "batch_index": 0, "next_rotate_at": ""}
        return data
    return {}

def save_manifest(data):
    MANIFEST_FILE.write_text(json.dumps(data))

# ── Batch calculation ─────────────────────────────────────────────────────────

def make_batches(processed, capacity_bytes):
    """Split processed files into batches that each fit within capacity."""
    usable = capacity_bytes - (RESERVE_KB * 1024)
    batches, batch, used = [], [], 0
    for item in processed:
        size = item[0].stat().st_size
        if batch and used + size > usable:
            batches.append(batch)
            batch, used = [item], size
        else:
            batch.append(item)
            used += size
    if batch:
        batches.append(batch)
    return batches

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Connecting to Immich at {IMMICH_URL}...")
    album_id = find_album(ALBUM_NAME)
    assets   = get_assets(album_id)

    # Sort consistently oldest→newest so batches are stable across runs
    assets.sort(key=lambda a: a.get("fileCreatedAt", ""))
    assets = assets[:MAX_ASSETS]
    print(f"Found {len(assets)} assets in '{ALBUM_NAME}'")

    current_ids = [a["id"] for a in assets]
    manifest    = load_manifest()
    now         = datetime.datetime.utcnow().isoformat()

    album_changed  = current_ids != manifest.get("asset_ids", [])
    time_to_rotate = now >= manifest.get("next_rotate_at", "")

    # ── Process all assets (uses cache, only downloads new ones) ──────────────
    processed = []
    for i, asset in enumerate(assets):
        aid   = asset["id"]
        atype = asset["type"]
        name  = asset.get("originalFileName", f"asset_{i}")

        print(f"  [{i+1}/{len(assets)}] {name} ({atype})", end="", flush=True)

        if atype == "IMAGE":
            cache_path = CACHE_DIR / f"{aid}.jpg"
            if cache_path.exists():
                print(" (cached)")
            else:
                suffix = Path(name).suffix or ".jpg"
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                try:
                    download_asset(aid, tmp_path)
                    process_image(tmp_path, cache_path)
                    print(f" ✓  ({cache_path.stat().st_size // 1024}KB)")
                except Exception as e:
                    print(f" FAILED — {e}")
                    cache_path.unlink(missing_ok=True)
                    continue
                finally:
                    tmp_path.unlink(missing_ok=True)
            processed.append((cache_path, f"{i:03d}.jpg"))

        elif atype == "VIDEO":
            cache_path = CACHE_DIR / f"{aid}.gif"
            if cache_path.exists():
                print(" (cached)")
            else:
                suffix = Path(name).suffix or ".mp4"
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                try:
                    download_asset(aid, tmp_path)
                    process_video(tmp_path, cache_path)
                    print(f" ✓ → GIF  ({cache_path.stat().st_size // 1024}KB)")
                except Exception as e:
                    print(f" FAILED — {e}")
                    cache_path.unlink(missing_ok=True)
                    continue
                finally:
                    tmp_path.unlink(missing_ok=True)
            processed.append((cache_path, f"{i:03d}.gif"))

        else:
            print(f" skipped (unsupported type: {atype})")

    if not processed:
        sys.exit("No files were processed — nothing to upload.")

    # ── Calculate batches based on actual device capacity ─────────────────────
    # Clear once to get accurate free space reading for batch sizing
    # (We only do this when we actually need to sync)

    if not album_changed and not time_to_rotate:
        print("Album unchanged and not time to rotate — nothing to do.")
        return

    # Clear to measure true capacity
    print(f"\nClearing display storage...")
    clear_device()
    capacity = free_bytes()
    if capacity:
        print(f"Device capacity: {capacity // 1024}KB available")
    else:
        capacity = 580 * 1024  # fallback if query fails

    batches = make_batches(processed, capacity)
    total   = len(processed)
    nb      = len(batches)

    print(f"Album has {total} files → {nb} batch{'es' if nb > 1 else ''} "
          f"of ~{total // nb if nb else total} files each")

    # ── Pick which batch to show ───────────────────────────────────────────────
    if nb == 1:
        # Everything fits — no rotation needed, only sync on album change
        if not album_changed:
            print("Everything fits in one batch and album is unchanged — nothing to do.")
            # Re-upload is already done (we cleared above), so re-upload batch 0
        batch_index = 0
    elif album_changed:
        batch_index = 0
        print(f"Album changed — resetting to batch 1/{nb}")
    else:
        batch_index = (manifest.get("batch_index", 0) + 1) % nb
        print(f"Rotating to batch {batch_index + 1}/{nb}")

    batch = batches[batch_index]

    # ── Upload selected batch ─────────────────────────────────────────────────
    space = capacity
    print(f"\nUploading batch {batch_index + 1}/{nb}  ({len(batch)} files)...")
    uploaded = failed = 0
    for j, (path, remote_name) in enumerate(batch):
        size_kb = path.stat().st_size // 1024
        print(f"  [{j+1}/{len(batch)}] {remote_name}  ({size_kb}KB)", end="", flush=True)
        try:
            upload_file(path, remote_name)
            space -= path.stat().st_size
            uploaded += 1
            print(f" ✓  (~{space // 1024}KB left)")
        except Exception as e:
            print(f" FAILED — {e}")
            failed += 1

    print(f"\nSetting album mode ({IMAGE_INTERVAL}s per image)...")
    set_album_mode()

    # ── Save manifest ─────────────────────────────────────────────────────────
    next_rotate = (datetime.datetime.utcnow() +
                   datetime.timedelta(minutes=BATCH_ROTATE_MINUTES)).isoformat()
    save_manifest({
        "asset_ids":     current_ids,
        "batch_index":   batch_index,
        "batch_count":   nb,
        "next_rotate_at": next_rotate if nb > 1 else "9999-12-31"
    })

    print(f"\nDone! Batch {batch_index + 1}/{nb} — "
          f"{uploaded} uploaded, {failed} failed.")
    if nb > 1:
        print(f"  Next batch rotates in ~{BATCH_ROTATE_MINUTES} minutes.")

if __name__ == "__main__":
    main()
