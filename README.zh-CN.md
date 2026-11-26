# iCloud 照片同步（iCloud Photo Sync）

一个简单的、带菜单的工具，用第三方下载器 [`icloudpd`](https://github.com/boredazfcuk/icloud_photos_downloader) 把 iCloud 照片库同步到本地文件夹。

支持 **多个 Apple ID**（每个账号一个独立子文件夹）、**可配置的备份地址**，以及 **定时同步**（Windows 任务计划程序，或 Linux/macOS 的 `cron`）。

> 说明：交互菜单为中文；工具本身可在任何能运行 `icloudpd` 的系统上使用。
> 英文版请见 [README.md](README.md)。

## 功能

- 把 iPhone / iCloud 照片同步到本地磁盘，按 `年/月` 归档。
- 多账号，每个账号在备份根目录下拥有独立子文件夹。
- 备份根目录与 icloudpd 路径均可通过 `config.ini` 配置。
- 两种无需人工介入的后台模式（供定时任务调用）：
  - `python sync_all.py --sync` —— 增量同步（连续 50 张已下载即停）。
  - `python sync_all.py --full` —— 全量下载（可加 `--accounts a,b,c` 指定账号）。
- **不保存密码**：登录时一次性输入密码 + 双重验证码，icloudpd 会保存会话凭证，之后同步无需密码。

## 为什么不用苹果官方 iCloud for Windows 客户端？

官方客户端通过 `gsa.apple.com` 认证，在某些网络下会被精确拦截（其他苹果域名正常，唯独它 TLS 握手被重置）。icloudpd 走的是另一套网页 API 认证通道，在官方客户端不通的环境下依然可用。本工具只是对 icloudpd 的一层封装。

## 环境要求

- Python 3.9+
- 已安装 [`icloudpd`](https://github.com/boredazfcuk/icloud_photos_downloader) 并在 PATH 中可用（或在 `config.ini` 里填完整路径）。
- 已开启 iCloud 照片的 Apple ID，且登录时能完成双重验证（密码 + 手机/设备验证码）。

## 安装

1. 安装 icloudpd（参考其文档），用 `icloudpd --help` 验证。
2. 克隆本仓库并进入目录：
   ```bash
   git clone https://github.com/OWL-JC/icloud-photo-sync.git
   cd icloud-photo-sync
   ```
3. （可选）复制配置样例并按需修改：
   ```bash
   cp config.ini.example config.ini
   ```
   首次运行 `sync_all.py` 也会自动生成一份默认 `config.ini`。

## 使用

运行交互菜单：

```bash
python sync_all.py
```

```
1. 登录 / 添加账号        # 输入 Apple ID，按提示输入密码和验证码
2. 管理账号（查看 / 删除）
3. 设置备份地址          # 更改照片存放位置
4. 全量下载（可选时间）  # 立即全量下载，或定时开始
5. 立即同步一次（增量）  # 手动跑一次增量同步
6. 设置每日自动同步      # 按选定时间创建每日计划任务
7. 查看 / 取消定时任务
8. 退出
```
## 后台（定时）模式

计划任务实际执行的就是下面这些命令，无需人工输入：

```bash
python sync_all.py --sync                                # 所有账号增量同步
python sync_all.py --full                                # 所有账号全量下载
python sync_all.py --full --accounts you@example.com     # 只同步指定账号
python sync_all.py --redact-log                          # 分享前把日志里的邮箱与路径脱敏
```

退出码（供定时任务与 CI 判断成败）：

| 退出码 | 含义 |
|---|---|
| `0` | 成功——有新照片，或已是最新 |
| `1` | 同步失败——没有账号、账号名写错、icloudpd 缺失/超时/运行异常、目录统计失败（目录丢失/无权限） |
| `2` | 用法错误——例如 `--accounts` 后面没有跟账号 |
| `3` | **登录状态失效**——icloudpd 返回非零退出码且没有产生任何文件变化，需要人工重新登录（见下） |

> 默认不删除磁盘上的照片；若在 `[settings]` 开启 `auto_delete = true`，则会按 iCloud 镜像删除。
> 非零退出码表示"本次同步没有完成"，不是"照片被删了"。

**登录过期怎么办**：在电脑前运行 `python sync_all.py --sync`（或用菜单第 `1` 项）。
检测到掉线时会打印醒目的重新登录指引；手动运行会直接问"是否现在重新登录？"，
回答 `y` 后输入 Apple ID 密码与手机验证码，登录完成会自动补跑一次同步。
定时任务（无人值守）不会等待输入，只写清日志并以退出码 `3` 结束，通知邮件也会写明处理方法。

## 配置说明（config.ini）

| 键 | 含义 |
|---|---|
| `backup_root` | 照片备份根目录；每个账号会在其下建独立子文件夹 |
| `cookie_dir` | icloudpd 保存登录凭证的目录，请勿手动改删；必须放在本机非同步目录，不要放进网盘或仓库 |
| `tool` | icloudpd 可执行文件路径（已在 PATH 中可直接写 `icloudpd`） |
| `domain` | iCloud 区域；**中国大陆填 `cn`**，其他地区留空 |
| `auto_delete` | 镜像删除——设为 `true` 时，iCloud 上已删除的照片本机也会同步删除（破坏性，由 `icloudpd --auto-delete` 实现，需 `icloudpd>=1.12.0`）。默认 `false` |
| `[account_x]` | 每个账号一小节：`apple_id` 与 `folder`（子文件夹名；留空 = 备份根目录） |
| `[notify]` | **可选。** 失败邮件提醒。设 `enabled=true` 并填好 `smtp_host` / `smtp_user` / `smtp_pass` / `to`（详见 `config.ini.example`）。同步失败（或磁盘空间过低）时自动发邮件。默认关闭。 |
| `[log]` | **可选。** `max_size_mb` + `keep`：`sync.log` 超过该大小就轮转，最多保留 `keep` 份旧日志 |
| `[disk]` | **可选。** `warn_free_gb`：备份盘剩余空间低于该值时预警（日志 + 邮件） |

### 可选增强功能

- **失败邮件提醒** —— 加 `[notify]` 段并设 `enabled=true`。任何一次同步失败（或磁盘空间过低）都会通过 SMTP 发邮件通知你，无人值守时也能第一时间知道。支持 SSL（465）或 STARTTLS（587）。
- **日志自动轮转** —— 加 `[log]` 段。`sync.log` 超过 `max_size_mb` 就轮转，保留最多 `keep` 份历史（`.1`、`.2`……）。
- **磁盘空间预警** —— 加 `[disk]` 段设 `warn_free_gb`。备份盘剩余低于该阈值时，日志（以及已开启的提醒邮件）会给出警告。

## 定时同步

同步是**纯本地**的——**不**需要 GitHub Actions，也不依赖自托管 runner。本仓库里的
`scheduled-sync.yml` 只是给“自己有自托管 runner”的人参考用的示例；推荐用下面的方式定时同步。

**Windows（推荐，非交互）：**

```bash
python install_scheduler.py --daily 21:00
# 或指定时间的一次性全量下载：
python install_scheduler.py --once 23:30 --accounts you@example.com
# 查看 / 删除已创建的任务：
python install_scheduler.py --show
python install_scheduler.py --remove
```

该脚本会在 Windows“任务计划程序”里创建一条任务，每天执行 `python sync_all.py --sync`
（或一次性执行 `python sync_all.py --full --accounts ...`），全程无需 GitHub。

**Windows（交互菜单）**：用菜单第 `6` 项创建每日任务（第 `4` 项可定时一次性全量下载）。

**Linux / macOS**：用 `cron`。例如每天 09:30 增量同步：
  ```cron
  30 9 * * * /usr/bin/python3 /path/to/icloud-photo-sync/sync_all.py --sync
  ```

## 持续集成 / GitHub Actions

仓库自带两个示例工作流（`.github/workflows/`）：

- `ci.yml`：推送或 PR 时自动做语法检查、ruff 静态检查与冒烟测试，并断言"失败场景必须返回非零退出码"（无账号、账号名写错、icloudpd 缺失、用法错误），覆盖 Python 3.9 / 3.10 / 3.12 × Ubuntu / Windows 矩阵。
- `scheduled-sync.yml`：**自托管 runner** 上的每日同步示例，默认只手动触发；启用方法见文件内注释（GitHub 托管的 runner 无法访问你的照片和凭证，所以必须用自托管 runner）。

## 安全提醒

- **不要透露 Apple ID 密码、双重验证码或 `cookie_dir` 里的内容**，维护者永远不会索要这些。
- `config.ini` 与 `logs/` 已被 `.gitignore` 排除：不要把个人路径、Apple ID 提交到仓库或贴进 issue。
- `logs/sync.log` 里含 Apple ID 和本机绝对路径，贴到 issue 或作为 artifact 上传前，先执行
  `python sync_all.py --redact-log` 脱敏。
- `cookie_dir` 等同于你整个 iCloud 照片库的访问凭据，必须放在本机非同步目录
  （不要放 OneDrive / Dropbox / iCloud Drive，也不要放进仓库）。

## 注意事项（避坑）

- **icloudpd 自身的退出码不可信**：参数错误时也可能返回 `0`（本工具会把它当时的原始报错写进日志并警告）。但只要它返回**非零**，一定视为失败，绝不再当成"没新照片"静默成功；本工具输出自己的退出码（`0`/`1`/`2`/`3`）。
- **凭证会过期**（通常几周到几个月）。登录失效时日志会明确提示"需要重新登录"并给出命令，手动运行会直接引导登录；定时任务以退出码 `3` 结束，不会卡在等待输入。
- **`--folder-structure` 必须是单个花括号块**：`"{:%Y/%m}"`，不能写成 `"{:%Y}/{:%m}"`。
- **"手机删除、电脑跟着删"（`--auto-delete`）为可选项**：在 `[settings]` 设 `auto_delete = true` 即可开启。开启后，iCloud 上已删除的照片本机也会同步删除（破坏性，透传给 `icloudpd --auto-delete`，需 `icloudpd>=1.12.0`）；关闭（默认）时，本工具**绝不会删除磁盘上已有的照片**，文件消失只会在 `logs/NEEDS_ATTENTION.flag` 留下"需关注"标记。
- 登录过程可能 1–3 分钟没有任何输出，这是正常现象，不要关闭窗口。

## 许可证

[MIT](LICENSE)
