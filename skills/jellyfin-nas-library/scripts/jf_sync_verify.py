#!/usr/bin/env python3
"""Jellyfin API verification and safe episode DTO sync helper.

Reads Jellyfin password interactively from stdin (skips blank lines).
Resolves host from ~/.ssh/config so no private IP is ever hardcoded or printed.
Handles Jellyfin 10.9+/10.10+ Authorization Token header and strips read-only
`Trickplay` fields before POST /Items/{id}.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import paramiko


def read_secret() -> str:
    while True:
        line = sys.stdin.readline()
        if line == "":
            raise EOFError("Unexpected EOF while reading password from stdin")
        val = line.rstrip("\r\n")
        if val:
            return val


class JellyfinClient:
    def __init__(self, host: str, port: int):
        self._base_url = f"http://{host}:{port}"
        self._auth_base = (
            'MediaBrowser Client="Jellyfin Organizer", Device="CLI", '
            'DeviceId="org-verify-01", Version="1.0.0"'
        )
        self._token = None
        self.user_id = None

    def call(self, method: str, path: str, body=None, timeout: int = 30):
        hdr = self._auth_base + (f', Token="{self._token}"' if self._token else "")
        headers = {
            "Accept": "application/json",
            "Authorization": hdr,
            "X-Emby-Authorization": hdr,
        }
        if self._token:
            headers["X-Emby-Token"] = self._token
        data_bytes = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self._base_url + path, data=data_bytes, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw.strip() else None)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {e.code} on {method} {path}: {err_body}") from e

    def authenticate(self, username: str, password: str) -> None:
        _, res = self.call("POST", "/Users/AuthenticateByName", {"Username": username, "Pw": password})
        self._token = res["AccessToken"]
        self.user_id = res["User"]["Id"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Jellyfin library state and optionally sync episode DTOs.")
    parser.add_argument("--ssh-alias", default="my-nas", help="Host alias in ~/.ssh/config")
    parser.add_argument("--port", type=int, default=8899, help="Jellyfin HTTP port")
    parser.add_argument("--username", default="satira", help="Jellyfin username")
    parser.add_argument("--trigger-refresh", action="store_true", help="Trigger POST /Library/Refresh before checking")
    parser.add_argument(
        "--sync-nfo-json",
        default=None,
        help="Optional JSON file mapping container video path -> {title, plot, aired} to sync Episode DTOs",
    )
    args = parser.parse_args()

    jf_pw = read_secret()

    ssh_cfg = paramiko.SSHConfig()
    with open(os.path.expanduser("~/.ssh/config"), encoding="utf-8") as f:
        ssh_cfg.parse(f)
    host = ssh_cfg.lookup(args.ssh_alias)["hostname"]

    jf = JellyfinClient(host, args.port)
    jf.authenticate(args.username, jf_pw)

    if args.trigger_refresh:
        st, _ = jf.call("POST", "/Library/Refresh")
        print(f"Triggered /Library/Refresh -> HTTP {st}")

    print("=== SCHEDULED TASKS ===")
    _, tasks = jf.call("GET", "/ScheduledTasks")
    for t in tasks:
        if t.get("Key") == "RefreshLibrary" or t.get("State") != "Idle":
            res = t.get("LastExecutionResult") or {}
            print(
                f"  Task={t.get('Name')} ({t.get('Key')}) | State={t.get('State')} "
                f"| Progress={t.get('CurrentProgressPercentage')} | LastStatus={res.get('Status')}"
            )

    if args.sync_nfo_json:
        with open(args.sync_nfo_json, encoding="utf-8") as f:
            ep_map = json.load(f)
        stats = {"matched": 0, "updated": 0, "already_ok": 0, "errors": 0}
        _, eps_res = jf.call(
            "GET",
            f"/Users/{jf.user_id}/Items?IncludeItemTypes=Episode&Recursive=true&Fields=Path,Overview,LockData",
        )
        for ep in eps_res.get("Items", []):
            ep_path = ep.get("Path")
            if ep_path not in ep_map:
                continue
            stats["matched"] += 1
            info = ep_map[ep_path]
            title = (info.get("title") or "").strip()
            plot = (info.get("plot") or "").strip()
            aired = (info.get("aired") or "").strip()
            need_update = (
                (title and ep.get("Name") != title)
                or (plot and ep.get("Overview") != plot)
                or not ep.get("LockData")
            )
            if not need_update:
                stats["already_ok"] += 1
                continue
            try:
                _, dto = jf.call("GET", f"/Users/{jf.user_id}/Items/{ep['Id']}")
                dto.pop("Trickplay", None)
                if title:
                    dto["Name"] = title
                if plot:
                    dto["Overview"] = plot
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", aired):
                    dto["PremiereDate"] = f"{aired}T00:00:00.0000000Z"
                    dto["ProductionYear"] = int(aired[:4])
                dto["LockData"] = True
                jf.call("POST", f"/Items/{ep['Id']}", dto)
                stats["updated"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"  [SYNC ERR] {ep_path}: {exc}", file=sys.stderr)
        print("=== EPISODE DTO SYNC ===")
        print(" ", stats)

    _, mov_res = jf.call("GET", f"/Users/{jf.user_id}/Items?IncludeItemTypes=Movie&Recursive=true&Fields=ImageTags")
    movies = sorted(mov_res.get("Items", []), key=lambda x: x.get("Name", ""))
    mov_no_img = [m.get("Name") for m in movies if "Primary" not in (m.get("ImageTags") or {})]

    _, ser_res = jf.call("GET", f"/Users/{jf.user_id}/Items?IncludeItemTypes=Series&Recursive=true&Fields=ImageTags")
    series = sorted(ser_res.get("Items", []), key=lambda x: x.get("Name", ""))
    ser_no_img = [s.get("Name") for s in series if "Primary" not in (s.get("ImageTags") or {})]

    _, sea_res = jf.call("GET", f"/Users/{jf.user_id}/Items?IncludeItemTypes=Season&Recursive=true&Fields=ImageTags,SeriesName,IndexNumber")
    seasons = sea_res.get("Items", [])
    sea_no_img = [
        f"{se.get('SeriesName')} S{se.get('IndexNumber')}"
        for se in seasons
        if "Primary" not in (se.get("ImageTags") or {})
    ]

    print("=== LIBRARY VERIFICATION ===")
    print(f"  Movies: {len(movies)} | Missing Primary: {mov_no_img}")
    print(f"  Series: {len(series)} | Missing Primary: {ser_no_img}")
    print(f"  Seasons: {len(seasons)} | Missing Primary: {sea_no_img}")

    _, media_res = jf.call(
        "GET",
        f"/Users/{jf.user_id}/Items?IncludeItemTypes=Movie,Episode&Recursive=true&Fields=MediaStreams,Path,SeriesName,ParentIndexNumber,IndexNumber",
    )
    zh_langs = {"chi", "zho", "zh", "cmn", "zh-cn", "zh-tw", "zh-hans", "zh-hant", "yue"}
    zh_re = re.compile(r"(简|繁|中|双语|chs|cht|sc|tc|gb|big5|chinese|jpsc|jptc|简体|繁体)", re.I)
    non_zh_subs = {}
    for it in media_res.get("Items", []):
        streams = [s for s in (it.get("MediaStreams") or []) if s.get("Type") == "Subtitle"]
        if not streams:
            continue
        has_zh = False
        desc = []
        for s in streams:
            lang = (s.get("Language") or "und").lower()
            title = (s.get("Title") or s.get("DisplayTitle") or "").strip()
            desc.append(f"{'EXT' if s.get('IsExternal') else 'INT'}:{lang}({title[:16]})")
            if lang in zh_langs or zh_re.search(title):
                has_zh = True
            elif s.get("IsExternal") and not re.search(r"\.(en|eng|fr|fre|fra|jp|jpn|ja)\.", s.get("Path") or "", re.I):
                has_zh = True
        if not has_zh:
            lbl = it.get("Name") if it.get("Type") == "Movie" else f"{it.get('SeriesName')} S{it.get('ParentIndexNumber') or 0:02d}"
            non_zh_subs.setdefault(lbl, []).append(desc)
    print(f"  Subtitle anomalies (soft subs present but no Chinese sub): {len(non_zh_subs)} groups")
    for lbl, lst in sorted(non_zh_subs.items()):
        print(f"    - {lbl} ({len(lst)} items): {lst[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
