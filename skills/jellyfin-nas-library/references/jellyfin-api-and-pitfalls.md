# Jellyfin API、Bangumi 刮削与自动化排障参考

本手册沉淀 NAS + Docker Jellyfin + Windows 远程自动化整理过程中验证过的接口细节与常见深坑。

---

## 1. Jellyfin 10.9+/10.10+ HTTP API 常见陷阱

### 1.1 认证头导致 `401 Unauthorized`
- **现象**：调用 `POST /Users/AuthenticateByName` 成功拿到 `AccessToken` 后，后续带 `X-Emby-Token` 请求却返回 `401`。
- **原因**：如果请求头中同时附带了不含 `Token="..."` 的 `Authorization: MediaBrowser ...`，较新版本 Jellyfin 会优先解析 `Authorization` 头并忽略 `X-Emby-Token`。
- **正确写法**：已登录后，在 `Authorization` 与 `X-Emby-Authorization` 中均拼接 `, Token="{token}"`，同时保留 `X-Emby-Token`：
  ```python
  auth_base = 'MediaBrowser Client="Jellyfin Organizer", Device="CLI", DeviceId="org-verify-01", Version="1.0.0"'
  hdr = auth_base + (f', Token="{token}"' if token else "")
  headers = {
      "Accept": "application/json",
      "Authorization": hdr,
      "X-Emby-Authorization": hdr,
  }
  if token:
      headers["X-Emby-Token"] = token
  ```

### 1.2 单集 `POST /Items/{id}` 返回 `HTTP 500`
- **现象**：通过 `GET /Users/{uid}/Items/{ep_id}` 拉取单集 DTO，修改 `Name`/`Overview`/`LockData` 后原样 `POST /Items/{ep_id}`，服务端报 `500 Internal Server Error`。
- **根因（服务端日志）**：
  `System.InvalidOperationException: Each parameter in the deserialization constructor on type 'MediaBrowser.Model.Dto.TrickplayInfoDto' must bind to an object property or field on deserialization.`
- **解法**：回写单集 DTO 前必须先移除只读的 `Trickplay` 字段：
  ```python
  dto.pop("Trickplay", None)
  dto["Name"] = title
  if plot:
      dto["Overview"] = plot
  if re.fullmatch(r"\d{4}-\d{2}-\d{2}", aired):
      dto["PremiereDate"] = f"{aired}T00:00:00.0000000Z"
      dto["ProductionYear"] = int(aired[:4])
  dto["LockData"] = True
  ```
- **补充**：`Series` 和 `Season` 的 DTO 不含 `Trickplay`，因此不会触发该错误，仅 `Episode` / `Movie` 等含进度条预览图的媒体条目会触发。

### 1.3 `EnableInternetProviders=false` 与刷新的配合
- 若媒体库 `options.xml` 关闭了联网刮削，或混装了 MetaShark / Bangumi 插件，单纯在磁盘修改 `.nfo` 后：
  - 普通库扫描可能跳过已有锁定条目或无法立即覆盖旧标题；
  - 对 `Season` 执行 `ReplaceAllMetadata=true` 存在重置季名的风险。
- **推荐做法**：磁盘写入完整 NFO（含 `<lockdata>true</lockdata>`）+ 通过 API 直接同步目标 `Series`/`Season`/`Episode` DTO + 必要时通过 `POST /Items/{id}/Images/Primary` 上传海报，保证磁盘与 Jellyfin SQLite 数据库双向一致。

### 1.4 区分 `RefreshLibrary` 与 `RefreshTrickplayImages`
- 新增多集高清剧集后，触发 `/Library/Refresh` 会连带拉起后台 `RefreshTrickplayImages`（调用 `ffmpeg` 逐集抽帧），可能持续数十分钟。
- 轮询 `GET /ScheduledTasks` 时，只需关注 `Key == "RefreshLibrary"` 的 `State` 是否回到 `Idle` 且 `LastExecutionResult.Status == "Completed"`，不要因 `RefreshTrickplayImages` 处于 `Running` 而卡死等待。

---

## 2. Bangumi v0 API 刮削规范

- **网络访问**：在 NAS 侧请求 `https://api.bgm.tv/v0/...` 时，按 NAS 实际代理配置（如本地回环代理）设置 `ProxyHandler`，并带上规范 `User-Agent` 与 `Accept: application/json`。
- **本篇分集拉取**：使用 `GET /v0/episodes?subject_id={id}&type=0&limit=100&offset={offset}` 分页拉取。
- **分割放送（Split-Cour）与多余集号处理**：
  - 同一季在 Bangumi 上可能拆为两个 `subject_id`（如前半季 + 后半季），需分别按 `(sort, ep)` 排序后再按播放先后顺序拼接。
  - 部分老番的 `type=0` 可能包含第 0 集或第 13 集特别篇，需按 `1 <= sort <= N` 过滤。
- **安全写入前提**：写入任何一季的 NFO 前，**必须同时满足**：
  1. `len(本地视频) == len(Bangumi分集) == 预期集数`；
  2. 每集标题（优先 `name_cn`，为空时回退 `name`）均非空。
  若不满足，立即跳过该季并输出实际计数供人工确认，绝不强行错位写入。

---

## 3. Windows + SSH 自动化避坑

1. **避免交互式密码读取被空行打断**：在 Windows ConPTY 环境下，多行 `stdin` 输入可能产生额外空行。读取凭据务必使用跳过空行的辅助函数：
   ```python
   def read_secret():
       while True:
           s = sys.stdin.readline()
           if s == "":
               raise EOFError("Unexpected EOF reading secret")
           s = s.rstrip("\r\n")
           if s:
               return s
   ```
2. **远程脚本传参零转义**：使用 Paramiko 执行远程 Python 时，优先通过 `ssh.exec_command("python3 -")` 并将脚本写入 `stdin`，再调用 `stdin.flush()` 与 `stdin.channel.shutdown_write()` 触发执行，彻底规避 Bash/PowerShell 多重引号转义与命令行长度限制。
3. **单次执行即退出**：所有自动化脚本应设计为单次执行、显式 `ssh.close()` 并正常返回退出码，不要编写常驻交互循环，避免后台任务挂起。
