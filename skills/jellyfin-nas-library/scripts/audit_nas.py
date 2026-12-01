#!/usr/bin/env python3
"""Read-only NAS Jellyfin media library audit script.

Reads NAS SSH password interactively from stdin (skips blank lines).
Resolves host/port/user from ~/.ssh/config so no private IP is ever hardcoded.
"""

import argparse
import json
import os
import sys
import paramiko


def read_secret() -> str:
    while True:
        line = sys.stdin.readline()
        if line == "":
            raise EOFError("Unexpected EOF while reading password from stdin")
        val = line.rstrip("\r\n")
        if val:
            return val


REMOTE_AUDIT_SCRIPT = r'''
import json
import os
import re
import sys

cfg = json.loads(sys.argv[1])
base_media = cfg["media_root"]
movies_dir = os.path.join(base_media, cfg["movies_sub"])
shows_dir = os.path.join(base_media, cfg["shows_sub"])
pending_dir = os.path.join(base_media, cfg["pending_sub"])
small_mb = cfg["small_video_mb"]

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".flv", ".rmvb", ".webm"}
SUB_EXTS = {".ass", ".ssa", ".srt", ".sub", ".idx", ".vtt", ".sup"}
BOOK_HINTS = ("小说", "漫画", "novel", "manga", "comic")


def walk_videos(root_dir):
    count = 0
    small_files = []
    if not os.path.isdir(root_dir):
        return 0, []
    for r, ds, fs in os.walk(root_dir):
        ds[:] = [d for d in ds if d != "@eaDir"]
        for f in fs:
            if os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                count += 1
                fp = os.path.join(r, f)
                try:
                    sz = os.path.getsize(fp)
                    if sz < small_mb * 1024 * 1024:
                        small_files.append({"path": fp, "size_bytes": sz})
                except OSError:
                    pass
    return count, small_files


def list_dirs(d):
    if not os.path.isdir(d):
        return []
    return sorted(x for x in os.listdir(d) if os.path.isdir(os.path.join(d, x)) and x != "@eaDir")


movies_dirs = list_dirs(movies_dir)
shows_dirs = list_dirs(shows_dir)
movies_vid_cnt, small_movies = walk_videos(movies_dir)
shows_vid_cnt, small_shows = walk_videos(shows_dir)

non_std_subdirs = []
trailing_space_dirs = []
for sd in shows_dirs:
    if sd != sd.strip():
        trailing_space_dirs.append(sd)
    sp = os.path.join(shows_dir, sd)
    for sub in sorted(os.listdir(sp)):
        subp = os.path.join(sp, sub)
        if not os.path.isdir(subp) or sub == "@eaDir":
            continue
        if sub != sub.strip():
            trailing_space_dirs.append(f"{sd}/{sub}")
        if re.fullmatch(r"Season \d+", sub) or sub in {"extras", ".actors", "theme-music"} or sub.endswith(".trickplay"):
            continue
        non_std_subdirs.append(f"{sd}/{sub}")

ext_sub_dups = []
for base_d in (movies_dir, shows_dir):
    if not os.path.isdir(base_d):
        continue
    for r, ds, fs in os.walk(base_d):
        ds[:] = [d for d in ds if d != "@eaDir"]
        vids_here = [os.path.splitext(f)[0] for f in fs if os.path.splitext(f)[1].lower() in VIDEO_EXTS]
        subs_here = [f for f in fs if os.path.splitext(f)[1].lower() in SUB_EXTS]
        for vst in vids_here:
            matched = sorted(sf for sf in subs_here if sf.startswith(vst + "."))
            if len(matched) > 1:
                ext_sub_dups.append({"dir": r, "video_stem": vst, "subs": matched})

pending_top = sorted(os.listdir(pending_dir)) if os.path.isdir(pending_dir) else []
pending_book_counts = {}
for top in pending_top:
    tp = os.path.join(pending_dir, top)
    if not os.path.isdir(tp):
        continue
    for sub in sorted(os.listdir(tp)):
        sp = os.path.join(tp, sub)
        if os.path.isdir(sp) and any(h in sub.lower() for h in BOOK_HINTS):
            fc = 0
            for r, ds, fs in os.walk(sp):
                ds[:] = [d for d in ds if d != "@eaDir"]
                fc += len(fs)
            pending_book_counts[f"{top}/{sub}"] = fc

out = {
    "movies_dirs": len(movies_dirs),
    "movies_videos": movies_vid_cnt,
    "shows_dirs": len(shows_dirs),
    "shows_videos": shows_vid_cnt,
    "non_std_show_subdirs": non_std_subdirs,
    "trailing_space_dirs": trailing_space_dirs,
    "external_sub_dups": ext_sub_dups,
    "small_movie_videos": small_movies,
    "small_show_videos_count": len(small_shows),
    "pending_top": pending_top,
    "pending_book_counts": pending_book_counts,
    "rollback_dir_exists": os.path.exists("/tmp/jf_nfo_rollback"),
}
print(json.dumps(out, ensure_ascii=False))
'''


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only NAS Jellyfin media library audit.")
    parser.add_argument("--ssh-alias", default="my-nas", help="Host alias in ~/.ssh/config")
    parser.add_argument("--media-root", default="/volume3/video", help="NAS media root path")
    parser.add_argument("--movies-sub", default="Anime Movies", help="Movies library subdirectory")
    parser.add_argument("--shows-sub", default="Anime Shows", help="Shows library subdirectory")
    parser.add_argument("--pending-sub", default="_Jellyfin-Pending", help="Pending intake subdirectory")
    parser.add_argument("--small-video-mb", type=int, default=50, help="Threshold (MB) to flag suspiciously small movie files")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()

    nas_pw = read_secret()

    ssh_cfg = paramiko.SSHConfig()
    with open(os.path.expanduser("~/.ssh/config"), encoding="utf-8") as f:
        ssh_cfg.parse(f)
    host_cfg = ssh_cfg.lookup(args.ssh_alias)
    host = host_cfg["hostname"]
    port = int(host_cfg.get("port", 22))
    user = host_cfg.get("user", "satira")

    payload = json.dumps({
        "media_root": args.media_root,
        "movies_sub": args.movies_sub,
        "shows_sub": args.shows_sub,
        "pending_sub": args.pending_sub,
        "small_video_mb": args.small_video_mb,
    })

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(host, port=port, username=user, password=nas_pw, timeout=20)
    try:
        cmd = f"python3 - {json.dumps(payload)}"
        stdin, stdout, stderr = ssh.exec_command(cmd, timeout=120)
        stdin.write(REMOTE_AUDIT_SCRIPT.encode("utf-8"))
        stdin.flush()
        stdin.channel.shutdown_write()

        out_text = stdout.read().decode("utf-8", errors="replace").strip()
        err_text = stderr.read().decode("utf-8", errors="replace").strip()
        rc = stdout.channel.recv_exit_status()
        if rc != 0 or not out_text:
            print(f"Remote audit failed (rc={rc}): {err_text}", file=sys.stderr)
            return 1

        data = json.loads(out_text.splitlines()[-1])
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        print("=== NAS MEDIA AUDIT SUMMARY ===")
        print(f"Movies dirs={data['movies_dirs']}, videos={data['movies_videos']}")
        print(f"Shows  dirs={data['shows_dirs']}, videos={data['shows_videos']}")
        print(f"Non-standard show subdirs ({len(data['non_std_show_subdirs'])}): {data['non_std_show_subdirs']}")
        print(f"Trailing-space dirs ({len(data['trailing_space_dirs'])}): {data['trailing_space_dirs']}")
        print(f"Duplicate external subs ({len(data['external_sub_dups'])}): {data['external_sub_dups'][:5]}")
        print(f"Suspicious small movies (<{args.small_video_mb}MB): {data['small_movie_videos']}")
        print(f"Pending top entries ({len(data['pending_top'])}): {data['pending_top']}")
        print(f"Pending protected book counts: {data['pending_book_counts']}")
        print(f"Temp rollback exists (/tmp/jf_nfo_rollback): {data['rollback_dir_exists']}")
        return 0
    finally:
        ssh.close()


if __name__ == "__main__":
    raise SystemExit(main())
