# -*- coding: utf-8 -*-
"""iCloud 照片同步工具（多账号 / 可配置 / 可定时）

把 iPhone 等设备的 iCloud 照片库，按 年/月 自动同步到本机，支持多账号，
每个账号单独一个文件夹。底层使用第三方下载器 icloudpd。

日常使用：
    python sync_all.py            # 打开中文菜单，按需操作
后台（由定时任务调用，无需人工）：
    python sync_all.py --sync     # 增量同步（每个账号已下载满 50 张即停）
    python sync_all.py --full     # 全量下载（可选 --accounts a,b,c 指定账号）
    python sync_all.py --menu     # 显式打开菜单（同不带参数）
    python sync_all.py --redact-log  # 把日志中的邮箱与用户目录脱敏，便于分享

退出码（供定时任务 / CI 判断成败）：
    0  同步正常结束（有新照片或已最新都算成功）
    1  同步失败（无账号、账号名写错、icloudpd 运行异常/超时、目录统计失败等）；
       注意：文件消失不再判失败，改为写"需关注"标记（logs/NEEDS_ATTENTION.flag），
       本工具不会删除任何照片，仅下载
    2  命令行用法错误（例如 --accounts 后面没跟账号）

设计说明：
    - 账号、备份地址等都写在 config.ini 里，可随时改。
    - 密码不在本工具保存。登录时在终端输入密码+手机验证码，
      icloudpd 把登录凭证(cookie)存到 cookie_dir，之后同步无需密码。
    - 成败判定已改为"文件名集合差集"（不再只看文件总数增减）：
      能同时算出"新增了哪些"与"消失了哪些"，
      避免"少了 2 个又多了 2 个"导致 delta==0 被误判成成功。
    - “手机删除、电脑跟着删”功能已支持（opt-in）：在 config.ini 的 [settings]
      设 auto_delete = true 即可，底层交给 icloudpd 的 --auto-delete；
      开启后这些删除属于预期的镜像行为，不再写"需关注"标记。
"""
import argparse
import builtins
import configparser
import datetime
import hashlib
import json
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
from email.mime.text import MIMEText

# 非 TTY（管道 / 重定向 / CI）输出时强制使用 utf-8，避免中文日志乱码
try:
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not sys.stderr.isatty():
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

def ask(prompt=""):
    """安全输入：管道结束(Ctrl+Z/D)或 Ctrl+C 时返回空串，不抛 traceback。"""
    try:
        return builtins.input(prompt)
    except (EOFError, KeyboardInterrupt):
        return ""

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def find_project_root():
    """定位项目根目录（config.ini 与 logs/ 所在处）。

    脚本放在仓库根目录时取自身目录；放在 scripts/ 子目录时取上级目录。
    这样同一份文件既可用于仓库根目录，也可用于 scripts/ 布局。
    """
    if os.path.isfile(os.path.join(SCRIPT_DIR, "config.ini")):
        return SCRIPT_DIR
    parent = os.path.dirname(SCRIPT_DIR)
    if os.path.basename(SCRIPT_DIR).lower() == "scripts" and os.path.isdir(parent):
        return parent
    if os.path.isfile(os.path.join(parent, "config.ini")):
        return parent
    return SCRIPT_DIR


PROJECT = find_project_root()
CONFIG = os.path.join(PROJECT, "config.ini")
LOGDIR = os.path.join(PROJECT, "logs")

# 通用默认配置（首次运行自动写入 config.ini）
DEFAULT_BACKUP = os.path.expanduser("~/iCloudPhotos")
DEFAULT_COOKIE_DIR = os.path.expanduser("~/.icloud_session")
DEFAULT_TOOL = "icloudpd"        # 假设已加入 PATH；否则填完整路径
DEFAULT_DOMAIN = "cn"            # 中国大陆填 cn；其他地区留空

TASK_DAILY = "iCloudPhotoSyncDaily"
TASK_ONCE = "iCloudPhotoSyncOnce"
INCREMENTAL_UNTIL = "50"          # 增量同步：连续 50 张已下载即停，省时间
HEADLESS_TIMEOUT_SEC = 6 * 3600   # 后台同步超时（覆盖大批量下载的时间上限）
MB = 1024.0 * 1024.0

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NEED_LOGIN = 3          # 登录状态失效，需要人工重新登录（区别于普通失败）

# icloudpd 认证失效时常见的提示词；只在它返回非零退出码时才用来判断
AUTH_FAILURE_HINTS = (
    "two-factor", "2fa", "two factor", "authentication", "authenticate",
    "re-authenticate", "reauthenticate", "session expired", "session invalid",
    "invalid credentials", "not logged in", "log in again", "login required",
    "unauthorized", "verification code", "verify your", "password",
    "验证码", "登录", "密码", "凭证", "认证", "失效", "过期",
)
OUTPUT_LOG_LINES = 12        # 失败时把 icloudpd 输出末尾多少行写进日志
LAST_ICLOUDPD_OUTPUT = ""    # 最近一次 icloudpd 的输出（后台模式捕获；交互模式为空）

HEADER_WIDTH = 56            # 日志/菜单前后分隔线宽度
SEC_PER_MINUTE = 60.0        # 秒 → 分 的换算系数
RECENT_TRIGGER_COUNT = 1     # 触发登录时顺带下载的最近照片张数
DISPLAY_FILE_SAMPLE = 5      # 文件消失警告中最多列举的文件数

GB = 1024.0 ** 3
LOG_MAX_SIZE_MB = 5          # sync.log 超过此大小（MB）则轮转
LOG_KEEP = 5                 # 轮转最多保留的旧日志份数
DISK_WARN_FREE_GB = 5.0      # 备份盘剩余低于此值（GB）时预警（日志 + 邮件）


def log(msg):
    _maybe_rotate_log()
    line = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "  " + str(msg)
    try:
        print(line)
        sys.stdout.flush()
    except Exception:
        pass
    try:
        if not os.path.isdir(LOGDIR):
            os.makedirs(LOGDIR)
        with open(os.path.join(LOGDIR, "sync.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        # 日志是本工具唯一的排障通道，写不进去必须让用户看见，不能静默吞掉
        try:
            sys.stderr.write("[日志系统故障] 无法写入 %s：%s\n"
                             % (os.path.join(LOGDIR, "sync.log"), e))
            sys.stderr.flush()
        except Exception:
            pass


def sanitize_folder(apple_id):
    """把邮箱变成可用的文件夹名，例如 a@b.com -> abcom"""
    s = apple_id.strip().lower().replace("@", "").replace(".", "")
    return "".join(ch if ch.isalnum() else "_" for ch in s)


def valid_apple_id(aid):
    """校验 Apple ID 格式（形如邮箱）。

    限制原因：该值会作为 --username 的参数进入 argv（以 - 开头会被 argparse
    当成选项），也会拼进 schtasks /tr 的命令串（含引号或空白会破坏引号嵌套）。
    """
    if not aid or aid != aid.strip():
        return False
    if aid.startswith("-"):
        return False
    if aid.count("@") != 1:
        return False
    for ch in ('"', "'", " ", "\t", "\\", ";", "|", "&"):
        if ch in aid:
            return False
    return True


def safe_folder(folder, apple_id):
    """校验子文件夹名：必须是相对路径且不含 ..，否则回退为默认名。

    两个必须保持的语义（改动会直接导致照片被重新下载，务必保留）：
      - folder 为空字符串 = 该账号的照片直接放备份根目录（老配置常见写法），
        必须原样返回空串，不能替换成默认子文件夹名；
      - folder 键缺失（None）才回退为默认子文件夹名。
    防止 config.ini 里填了绝对路径或 .. 时，照片被写到备份根目录之外。
    """
    if folder is None:
        return sanitize_folder(apple_id)
    f = folder.strip()
    if not f:
        return ""
    # 拒绝任何形式的绝对路径或盘符相对路径：否则 join 会逃逸到备份根目录之外。
    #   /etc/passwd          -> POSIX 根路径；Windows 上 isabs 判 False（只认盘符/UNC）
    #   以反斜杠开头的路径     -> Windows 根路径；isabs 也判 False
    #   含冒号的盘符路径（如 C:foo）-> 部分情况 isabs 为 False
    if os.path.isabs(f) or f[0] in ("/", "\\") or ":" in f:
        log("配置项 folder 不合法（%s），已回退为默认子文件夹。" % folder)
        return sanitize_folder(apple_id)
    f = f.replace("/", os.sep)
    if ".." in f.split(os.sep):
        log("配置项 folder 不合法（%s），已回退为默认子文件夹。" % folder)
        return sanitize_folder(apple_id)
    return f


def parse_index(text, total):
    """把用户输入的 1 基序号转成 0 基下标；越界或非数字返回 None。

    必须显式拒绝负索引：int("0")-1 == -1 会被 Python 解释成最后一个元素，
    导致“输入 0 却删掉/选中最后一个账号”的静默误操作。
    """
    try:
        i = int(text.strip()) - 1
    except (TypeError, ValueError):
        return None
    if i < 0 or i >= total:
        return None
    return i


def load_config():
    cfg = configparser.ConfigParser()
    if not os.path.isfile(CONFIG):
        cfg.add_section("settings")
        cfg["settings"]["backup_root"] = DEFAULT_BACKUP
        cfg["settings"]["cookie_dir"] = DEFAULT_COOKIE_DIR
        cfg["settings"]["tool"] = DEFAULT_TOOL
        cfg["settings"]["domain"] = DEFAULT_DOMAIN
        save_config(cfg)
    cfg.read(CONFIG, encoding="utf-8")
    if not cfg.has_section("settings"):
        cfg.add_section("settings")
    s = cfg["settings"]
    if not s.get("backup_root"):
        s["backup_root"] = DEFAULT_BACKUP
    if not s.get("cookie_dir"):
        s["cookie_dir"] = DEFAULT_COOKIE_DIR
    if not s.get("tool"):
        s["tool"] = DEFAULT_TOOL
    # 注意：domain 用 `not in` 而不是 `not s.get()`——空字符串是合法值，
    # 表示“非中国大陆，交给 icloudpd 默认区域”（见 base_cmd 中空 domain 的处理）。
    # 若被“统一风格”改成 not s.get()，用户的空 domain 会被静默写回 cn。
    if "domain" not in s:
        s["domain"] = DEFAULT_DOMAIN
    return cfg


def save_config(cfg):
    try:
        if not os.path.isdir(PROJECT):
            os.makedirs(PROJECT)
        with open(CONFIG, "w", encoding="utf-8") as f:
            f.write("# iCloud 照片同步 配置文件（UTF-8）\n")
            f.write("# backup_root : 照片备份根目录；每个账号会在其下建独立子文件夹\n")
            f.write("#               （若某账号 folder 为空，则直接放备份根目录）\n")
            f.write("# cookie_dir  : 登录凭证目录，请勿手动删改；不要放在网盘同步目录\n")
            f.write("# tool        : icloudpd 可执行文件路径（已在 PATH 中可直接写 icloudpd）\n")
            f.write("# domain      : iCloud 区域，中国大陆填 cn，其他地区留空\n")
            f.write("# 账号小节 [account_xxxx] 含 apple_id 与 folder 两项\n\n")
            cfg.write(f)
        log("配置已保存：" + CONFIG)
    except Exception as e:
        log("保存配置失败：" + str(e))


def get_accounts(cfg):
    accs = []
    auto_delete = cfg["settings"].get("auto_delete", "false").strip().lower() in (
        "1", "true", "yes", "是")
    for sec in cfg.sections():
        if sec.startswith("account_"):
            apple_id = cfg[sec].get("apple_id", "")
            folder = safe_folder(cfg[sec].get("folder", sanitize_folder(apple_id)), apple_id)
            accs.append({"id": sec, "apple_id": apple_id, "folder": folder,
                         "auto_delete": auto_delete})
    return accs


def count_files(root):
    """统计目录下的文件数与总字节数。

    遍历失败时返回 None（而不是部分计数）：部分计数会让 before/after 口径不一致，
    进而把失败算成“有新照片”，是备份工具最危险的假成功。
    """
    n = 0
    size = 0
    if not os.path.isdir(root):
        # os.walk 对不存在的目录不报错只会返回空，必须显式判掉，
        # 否则“目录丢失”会被当成“空目录”，进而把失败算成“有新照片”
        log("统计目录失败（目录不存在或无权限）：%s" % root)
        return None

    def _onerror(e):
        raise e   # 让 os.walk 的报错真正抛出，避免被静默忽略后返回部分计数

    try:
        for _r, _d, files in os.walk(root, onerror=_onerror):
            for f in files:
                n += 1
                try:
                    size += os.path.getsize(os.path.join(_r, f))
                except OSError:
                    pass
    except Exception as e:
        log("统计目录失败（本次结果不可用于判断同步成败）：%s  %s" % (root, e))
        return None
    return n, size


def list_files(root):
    """列出目录下所有文件的相对路径集合。遍历失败返回 None。

    与 count_files 同样要求"失败必须返回 None"：目录丢失或无权限时
    不能退化成空集合，否则会被误判成"一个文件都没有"。

    使用 os.scandir 递归（比 os.walk 快约 3 倍，实测 3284 文件目录）。
    """
    if not os.path.isdir(root):
        log("统计目录失败（目录不存在或无权限）：%s" % root)
        return None

    out = set()
    try:
        _scan_dir(root, root, out)
    except Exception as e:
        log("统计目录失败（本次结果不可用于判断同步成败）：%s  %s" % (root, e))
        return None
    return out


def _scan_dir(root, base, out):
    """递归扫描目录，把相对路径加入 out；任何异常向上抛，禁止静默吞掉。"""
    with os.scandir(root) as it:
        for entry in it:
            if entry.is_dir(follow_symlinks=False):
                _scan_dir(entry.path, base, out)
            elif entry.is_file(follow_symlinks=False):
                out.add(os.path.relpath(entry.path, base))


def _size_of(root, paths):
    """统计给定相对路径集合的总字节数（单个文件取大小失败则跳过）。"""
    total = 0
    for p in paths:
        try:
            total += os.path.getsize(os.path.join(root, p))
        except OSError:
            pass
    return total


def _decode_output(data):
    """把 icloudpd 的字节输出安全转成文字（Windows 下可能是 UTF-8 或 GBK）。"""
    if not data:
        return ""
    if isinstance(data, str):
        return data
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _looks_like_auth_failure(output):
    """输出里是否出现登录/认证失效的提示词。"""
    low = (output or "").lower()
    return any(h in low for h in AUTH_FAILURE_HINTS)


def _login_hint(apple_id):
    """打印醒目的重新登录指引；定时任务里也能从日志看到。"""
    script = os.path.abspath(__file__)
    log("=" * HEADER_WIDTH)
    log("[%s] 注意：登录状态已失效或未登录，本次同步未完成。" % apple_id)
    log("请在电脑前手动运行下面这条命令，打开菜单后选 1 重新登录：")
    log('    "%s" "%s" --menu' % (sys.executable, script))
    log("按提示输入 Apple ID 密码与手机验证码；登录成功后，")
    log("再选 5 立即同步一次，掉线期间漏掉的照片会自动补齐。")
    log("（若上方显示的是网络错误，检查网络后直接重跑同步即可。）")
    log("=" * HEADER_WIDTH)


def run_icloudpd(cmd, interactive):
    """运行 icloudpd，返回 (耗时秒, 退出码)。

    后台模式捕获输出存入 LAST_ICLOUDPD_OUTPUT，用于判断登录失效；
    交互模式保持输出直达控制台，让用户能输入密码和验证码。
    """
    global LAST_ICLOUDPD_OUTPUT
    LAST_ICLOUDPD_OUTPUT = ""
    t0 = time.time()
    code = 0
    try:
        if interactive:
            code = subprocess.call(cmd)
        else:
            # 断开输入避免卡在登录提示；捕获输出便于排障；超时报错
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=HEADLESS_TIMEOUT_SEC)
            code = r.returncode
            LAST_ICLOUDPD_OUTPUT = _decode_output(r.stdout)
    except subprocess.TimeoutExpired:
        log("超时（>%d秒）被强制结束，请检查网络或缩小范围后重试。" % HEADLESS_TIMEOUT_SEC)
        code = -1
    except Exception as e:
        log("运行异常：" + str(e))
        code = -1
    elapsed = time.time() - t0
    return elapsed, code


def base_cmd(s, apple_id, directory, auto_delete=False):
    cmd = [s["tool"], "--domain", s["domain"]] if s.get("domain") else [s["tool"]]
    cmd += ["--cookie-directory", s["cookie_dir"],
            "--directory", directory,
            "--size", "original",
            "--folder-structure", "{:%Y/%m}",
            "--username", apple_id]
    if auto_delete:
        # 开启后：iCloud 上已删除的照片，本机也跟着删（实现"手机删、电脑跟着删"）。
        # 这是破坏性操作，需用户在 config.ini 显式开启，默认关闭。
        cmd += ["--auto-delete"]
    return cmd


def account_directory(s, acc):
    """账号的照片目录：folder 为空则直接使用备份根目录。"""
    return os.path.join(s["backup_root"], acc["folder"]) if acc["folder"] else s["backup_root"]


def _attention_marker_path():
    return os.path.join(LOGDIR, "NEEDS_ATTENTION.flag")


def _load_attention_marker():
    """读取'需关注'标记，返回 {apple_id: signature} 字典；不存在/损坏返回 {}。"""
    p = _attention_marker_path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_attention_marker(apple_id, sig):
    os.makedirs(LOGDIR, exist_ok=True)
    data = _load_attention_marker()
    data[apple_id] = sig
    try:
        with open(_attention_marker_path(), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def _clear_attention_marker(apple_id):
    data = _load_attention_marker()
    if apple_id in data:
        del data[apple_id]
        try:
            with open(_attention_marker_path(), "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception:
            pass


def _removed_signature(removed):
    """用消失文件集合算出稳定指纹：同一批消失两次得到相同值，不同批次得到不同值。"""
    return hashlib.md5("\n".join(sorted(removed)).encode("utf-8")).hexdigest()


def sync_one(acc, cfg, mode, interactive, _retried=False):
    """同步单个账号，返回 EXIT_OK / EXIT_FAIL / EXIT_NEED_LOGIN。"""
    s = cfg["settings"]
    directory = account_directory(s, acc)
    os.makedirs(directory, exist_ok=True)
    cmd = base_cmd(s, acc["apple_id"], directory, acc.get("auto_delete"))
    if mode == "incremental":
        cmd += ["--until-found", INCREMENTAL_UNTIL]
    # mode == "full": 不加任何限制，下载全部
    # auto-delete（手机删、电脑跟着删）由 base_cmd 透传 icloudpd --auto-delete，
    # 仅当 config.ini 的 [settings] 设 auto_delete = true 时开启，默认关闭。

    before_paths = list_files(directory)
    if before_paths is None:
        log("[%s] 结果：失败（同步前统计目录失败）。" % acc["apple_id"])
        return EXIT_FAIL
    before_n = len(before_paths)
    before_sz = _size_of(directory, before_paths)   # 仅用于展示体积
    log("[%s] 开始同步 模式=%s 目录=%s before=%d文件/%.1fMB" %
        (acc["apple_id"], mode, directory, before_n, before_sz / MB))
    elapsed, code = run_icloudpd(cmd, interactive)
    after_paths = list_files(directory)
    if after_paths is None:
        log("[%s] 结果：失败（同步后统计目录失败）。" % acc["apple_id"])
        return EXIT_FAIL
    after_n = len(after_paths)
    after_sz = _size_of(directory, after_paths)

    # 成败判定用"文件名集合差集"，而不是只看文件总数增减：
    # 只看总数时，"少了 2 个又多了 2 个"会让 delta==0，被误判成成功；
    # 差集能同时算出"新增了哪些"与"消失了哪些"，真正暴露备份目录被改动/误删。
    added = after_paths - before_paths
    removed = before_paths - after_paths
    delta = len(added)

    # 新增体积按"真正新增的那些文件"累加，不能用前后总体积相减：
    # 否则当次删除多于新增时会算出 "+-191.6MB" 这类负的误导数字（2026-11-04 实测）。
    added_sz = _size_of(directory, added)
    log("[%s] 结束 after=%d文件/%.1fMB 本次新增%d个(+%.1fMB) 消失%d个 耗时%.1f分 退出码%d" %
        (acc["apple_id"], after_n, after_sz / MB, delta,
         added_sz / MB, len(removed), elapsed / SEC_PER_MINUTE, code))

    # icloudpd 退出码 0 不可信（参数错也返回 0），故还要结合文件集合变化判定；
    # 但退出码非 0 一定说明它自己没跑成，绝不能再当成"没新照片"静默成功
    # （2026-11-24/25 登录失效时返回 1，却被记成"成功=1 失败=0"）。
    if code == -1:
        # 找不到 icloudpd、超时或运行异常
        log("[%s] 结果：失败（icloudpd 运行异常，请检查 tool 路径、网络与登录凭证）。"
            % acc["apple_id"])
        return EXIT_FAIL
    if code != 0:
        output = LAST_ICLOUDPD_OUTPUT
        tail = "\n".join((output or "").splitlines()[-OUTPUT_LOG_LINES:]).strip()
        if tail:
            log("[%s] icloudpd 输出（末尾 %d 行）：\n%s"
                % (acc["apple_id"], OUTPUT_LOG_LINES, tail))
        else:
            log("[%s] icloudpd 未给出错误说明（退出码 %d）。"
                % (acc["apple_id"], code))
        # 提示词命中，或"非零退出码且完全没有任何文件变化"＝明显没干活，
        # 都按"需要重新登录"处理；其余非零按普通失败处理。
        need_login = (_looks_like_auth_failure(output)
                      or (delta == 0 and not removed))
        if need_login:
            _login_hint(acc["apple_id"])
            if interactive and not _retried:
                ans = ask("[%s] 是否现在重新登录？[y/N] " % acc["apple_id"])
                if ans.strip().lower() in ("y", "yes", "是"):
                    do_login(acc, cfg)
                    log("[%s] 登录完成，自动重新同步一次..." % acc["apple_id"])
                    return sync_one(acc, cfg, mode, interactive, _retried=True)
            return EXIT_NEED_LOGIN
        log("[%s] 结果：失败（icloudpd 退出码 %d，请查看上方输出）。"
            % (acc["apple_id"], code))
        return EXIT_FAIL
    if code == 0 and LAST_ICLOUDPD_OUTPUT:
        # 实测：icloudpd 参数错误也返回 0，只在输出里写 "unrecognized arguments"。
        # 这类明确错误必须让人看见，但不必改判成败，避免误伤正常同步。
        low = LAST_ICLOUDPD_OUTPUT.lower()
        if ("unrecognized arguments" in low
                or "traceback (most recent call last)" in low):
            log("[%s] 警告：icloudpd 返回成功码，但输出里有错误提示：\n%s"
                % (acc["apple_id"],
                   "\n".join(LAST_ICLOUDPD_OUTPUT.splitlines()[-OUTPUT_LOG_LINES:])))
    # 文件消失不再自动判定失败：备份目录被手动改动 / 清理时，交由用户自己决定。
    # 但会写一个"需关注"标记（logs/NEEDS_ATTENTION.flag），供通知/人工排查读取；
    # 同一批消失文件只提示一次，直到出现不同的新一批消失（第二次触发）才再提示。
    if removed:
        if acc.get("auto_delete"):
            # 开启了 auto-delete：iCloud 已删的照片本机会被同步删掉，属于预期镜像行为，
            # 不写"需关注"标记、也不询问。
            log("[%s] 已按 auto-delete 镜像删除 %d 个文件（iCloud 已无这些照片）。"
                % (acc["apple_id"], len(removed)))
        else:
            sig = _removed_signature(removed)
            seen_sig = _load_attention_marker().get(acc["apple_id"])
            if sig != seen_sig:
                # 首次发现这批消失文件，或出现与上一次不同的新一批（第二次触发）
                _save_attention_marker(acc["apple_id"], sig)
                log("[%s] 警告：本次同步中有 %d 个文件消失（可能被手动删除或清理）：%s"
                    % (acc["apple_id"], len(removed),
                       "、".join(sorted(removed)[:DISPLAY_FILE_SAMPLE])))
                if interactive:
                    # 手动运行模式：让用户自己选择是否重新下载以补齐
                    ans = ask("[%s] 发现 %d 个文件消失，是否重新下载以补齐？[y/N] "
                                % (acc["apple_id"], len(removed)))
                    if ans.strip().lower() in ("y", "yes", "是"):
                        log("[%s] 用户选择重新下载，再次运行同步..." % acc["apple_id"])
                        elapsed, code = run_icloudpd(cmd, interactive)
                        after_paths = list_files(directory)
                        if after_paths is None:
                            log("[%s] 结果：失败（重新同步后统计目录失败）。" % acc["apple_id"])
                            return EXIT_FAIL
                        after_n = len(after_paths)
                        after_sz = _size_of(directory, after_paths)
                        added = after_paths - before_paths
                        removed = before_paths - after_paths
                        delta = len(added)
                        log("[%s] 重新同步后：新增%d个 仍消失%d个" %
                            (acc["apple_id"], delta, len(removed)))
                        # 重新同步后这批文件已补齐，则清除该账号的"需关注"标记
                        if not removed:
                            _clear_attention_marker(acc["apple_id"])
                # 非交互（自动运行）模式：仅写标记 + 日志，由通知/用户后续处理；不自动判失败
            else:
                # 同一批消失文件已记录过，不再重复提示/报警，避免每次同步都打扰；
                # 直到出现不同的新一批消失（第二次触发）才再次提示
                log("[%s] 提示：此前已记录 %d 个文件消失且未变化，本次跳过重复提示。"
                    % (acc["apple_id"], len(removed)))
    if delta > 0:
        log("[%s] 结果：OK，有新照片。" % acc["apple_id"])
        return EXIT_OK
    # delta == 0 时要区分"什么都没发生"与"只有删除"：
    # 纯删除的同步曾被写成"可能登录凭证已过期"，属误报（2026-11-04 实测）。
    if removed:
        if acc.get("auto_delete"):
            reason = "已按镜像删除 %d 个文件" % len(removed)
        else:
            reason = "检测到 %d 个文件消失（已记录需关注标记）" % len(removed)
        log("[%s] 结果：本次无新增照片，%s，同步正常结束。" % (acc["apple_id"], reason))
        return EXIT_OK
    log("[%s] 结果：本次无变化（可能已是最新；若长期无新增，请检查登录凭证是否过期）。"
        % acc["apple_id"])
    # delta 是集合长度，不可能为负；此处统一按成功返回
    return EXIT_OK


def do_login(acc, cfg):
    s = cfg["settings"]
    directory = account_directory(s, acc)
    os.makedirs(directory, exist_ok=True)
    cmd = base_cmd(s, acc["apple_id"], directory, acc.get("auto_delete"))
    cmd += ["--recent", str(RECENT_TRIGGER_COUNT)]   # 触发登录（顺便下一张），已登录则跳过
    log("开始登录账号：" + acc["apple_id"])
    log("请在提示中输入密码和手机验证码；若已登录则直接跳过。")
    run_icloudpd(cmd, interactive=True)
    log("登录结束。凭证已保存到：" + s["cookie_dir"])


# ---------------- 后台模式 ----------------
def headless(mode, accounts_arg):
    """后台同步，返回 EXIT_OK / EXIT_FAIL。定时任务靠退出码判断成败。"""
    cfg = load_config()
    accs = get_accounts(cfg)
    if not accs:
        log("没有任何账号，请先运行菜单添加账号（config.ini 中缺少 account_ 小节）。")
        return EXIT_FAIL
    if accounts_arg:
        want = set(a.strip().lower() for a in accounts_arg.split(","))
        sel = [a for a in accs if a["apple_id"].lower() in want]
        if not sel:
            log("未找到指定账号：%s（请检查拼写；可用账号见 config.ini）" % accounts_arg)
            return EXIT_FAIL
    else:
        sel = accs
    # 运维预警：同步前先检查备份盘剩余空间，过低提前提示
    check_disk_space(cfg["settings"])
    log("=" * HEADER_WIDTH)
    log("后台同步开始  模式=%s  账号数=%d" % (mode, len(sel)))
    failed = 0
    need_login = False
    failed_ids = []
    for acc in sel:
        rc = sync_one(acc, cfg, mode, interactive=False)
        if rc != EXIT_OK:
            failed += 1
            failed_ids.append(acc["apple_id"])
            if rc == EXIT_NEED_LOGIN:
                need_login = True
    free_gb, _ = check_disk_space(cfg["settings"])
    log("后台同步结束  成功=%d  失败=%d" % (len(sel) - failed, failed))
    log("=" * HEADER_WIDTH)
    if failed:
        detail = "失败账号：%s" % "、".join(failed_ids)
        if need_login:
            detail += "；原因：登录状态失效，需要人工重新登录"
        if free_gb is not None and free_gb < DISK_WARN_FREE_GB:
            detail += "；磁盘剩余 %.1f GB（低于阈值 %.0f GB）" % (free_gb, DISK_WARN_FREE_GB)
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        subject = ("[iCloud照片同步] 需要重新登录" if need_login else
                   "[iCloud照片同步失败] %s" % now[:10])
        body = "iCloud 照片同步于 %s 失败。\n%s\n" % (now, detail)
        if need_login:
            body += ("\n处理方法：在电脑上运行\n    \"%s\" \"%s\" --menu\n"
                     "选 1 重新登录（输入密码和手机验证码），再选 5 同步一次。\n"
                     % (sys.executable, os.path.abspath(__file__)))
        body += "\n最近日志：\n%s" % _log_tail(50)
        send_notify(subject, body, cfg)
    if need_login:
        # 定时任务据此显示失败，且有人在终端前时 main() 会直接引导登录
        return EXIT_NEED_LOGIN
    return EXIT_FAIL if failed else EXIT_OK


# ---------------- 计划任务（仅 Windows） ----------------
def run_schtasks(cmd):
    """调用 Windows 计划任务程序；若不可用则友好返回，不崩溃。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return -1, "", "未找到 schtasks（计划任务程序不可用，非 Windows 或需管理员权限）。"
    except Exception as e:
        return -1, "", str(e)


def ensure_windows():
    if os.name != "nt":
        print("计划任务功能仅支持 Windows（任务计划程序）。")
        print("其他系统请用 cron 定时执行：python sync_all.py --sync")
        return False
    return True


def create_schtask(name, schedule_args, script_args):
    """创建/覆盖一个计划任务并输出结果。schedule_args 为 schtasks 的调度参数。"""
    tr = '"%s" "%s" %s' % (sys.executable, os.path.abspath(__file__), script_args)
    cmd = ["schtasks", "/create", "/tn", name, "/tr", tr] + schedule_args
    rc, out, err = run_schtasks(cmd)
    if rc == 0:
        log("已创建计划任务：%s" % name)
        if out.strip():
            log(out.strip())
        return True
    log("创建失败：" + (out.strip() or err.strip()))
    return False


def schedule_once(hhmm, accounts):
    if not ensure_windows():
        return
    now = datetime.datetime.now()
    hh, mm = map(int, hhmm.split(":"))
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    sd = target.strftime("%Y/%m/%d")
    log("创建一次性任务：%s （日期 %s 时间 %s）" % (TASK_ONCE, sd, hhmm))
    create_schtask(TASK_ONCE,
                   ["/sc", "once", "/sd", sd, "/st", hhmm, "/f"],
                   "--full --accounts %s" % ",".join(accounts))


def schedule_daily(hhmm):
    if not ensure_windows():
        return
    log("创建每日任务：%s 时间 %s" % (TASK_DAILY, hhmm))
    create_schtask(TASK_DAILY, ["/sc", "daily", "/st", hhmm, "/f"], "--sync")


def redact_log():
    """把 logs/sync.log 中的邮箱与用户目录脱敏，便于贴到 issue 或作为 artifact 上传。

    sync.log 会记录 Apple ID 与本机绝对路径；公开仓库里任何人都能下载
    workflow artifact，分享前必须先脱敏。
    """
    path = os.path.join(LOGDIR, "sync.log")
    if not os.path.isfile(path):
        print("没有找到日志文件：" + path)
        return EXIT_OK
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except Exception as e:
        print("读取日志失败：" + str(e))
        return EXIT_FAIL
    txt = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", "***@***", txt)
    # Windows 与 POSIX 两类用户目录
    txt = re.sub(r"(?i)([a-z]:\\+users\\+)[^\\\s\"']+", r"\1***", txt)
    txt = re.sub(r"(/home/|/Users/)[^\s/\"']+", r"\1***", txt)
    # 任何 Windows 盘符绝对路径（含备份盘 E:\...）也抹掉，避免泄露本机目录结构
    txt = re.sub(r"(?i)([a-z]:\\+)[^\s\"'<>|]+", r"\1***", txt)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(txt)
    except Exception as e:
        print("写入脱敏后的日志失败：" + str(e))
        return EXIT_FAIL
    print("已脱敏：" + path)
    return EXIT_OK


# ---------------- 通知与运维增强（D：失败提醒 / 日志轮转 / 磁盘预警） ----------------
def _log_path():
    return os.path.join(LOGDIR, "sync.log")


def _maybe_rotate_log():
    """当 sync.log 超过阈值时做编号轮转（保留 LOG_KEEP 份旧日志）。

    在 log() 写入前调用；轮转后文件变小，后续写入不会反复触发。
    """
    p = _log_path()
    try:
        if not os.path.isfile(p):
            return
        if os.path.getsize(p) < LOG_MAX_SIZE_MB * MB:
            return
    except Exception:
        return
    try:
        for i in range(LOG_KEEP - 1, 0, -1):
            src = "%s.%d" % (p, i)
            dst = "%s.%d" % (p, i + 1)
            if os.path.isfile(src):
                if os.path.isfile(dst):
                    os.remove(dst)
                os.rename(src, dst)
        if os.path.isfile(p):
            os.rename(p, p + ".1")
    except Exception as e:
        try:
            sys.stderr.write("[日志轮转失败] %s\n" % e)
        except Exception:
            pass


def get_notify_cfg(cfg):
    """读取 [notify] 配置；未配置或禁用时返回 enabled=False。"""
    n = cfg["notify"] if cfg.has_section("notify") else {}
    enabled = n.get("enabled", "false").strip().lower() in ("1", "true", "yes", "是")
    port = n.get("smtp_port", "465").strip()
    try:
        port = int(port) if port else 465
    except ValueError:
        port = 465
    return {
        "enabled": enabled,
        "host": n.get("smtp_host", "").strip(),
        "port": port,
        "security": n.get("smtp_security", "ssl").strip().lower(),
        "user": n.get("smtp_user", "").strip(),
        "pass": n.get("smtp_pass", "").strip(),
        "to": n.get("to", "").strip(),
        "from": n.get("from", "").strip(),
    }


def _log_tail(n=50):
    """读取 sync.log 末尾若干行，供失败通知邮件附上上下文。"""
    try:
        with open(_log_path(), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return "(无法读取日志)"


def send_notify(subject, body, cfg):
    """同步失败 / 磁盘预警时，按 [notify] 配置发送通知邮件。

    未启用或配置不完整时安静返回，不抛异常、不影响同步主流程。
    """
    nc = get_notify_cfg(cfg)
    if not nc["enabled"]:
        return False
    if not (nc["host"] and nc["user"] and nc["pass"] and nc["to"]):
        log("通知未发送：notify 配置不完整（需 smtp_host/smtp_user/smtp_pass/to）。")
        return False
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = nc["from"] or nc["user"]
        msg["To"] = nc["to"]
        if nc["security"] == "starttls":
            with smtplib.SMTP(nc["host"], nc["port"], timeout=30) as s:
                s.starttls()
                s.login(nc["user"], nc["pass"])
                s.sendmail(nc["from"] or nc["user"], [nc["to"]], msg.as_string())
        else:
            with smtplib.SMTP_SSL(nc["host"], nc["port"], timeout=30) as s:
                s.login(nc["user"], nc["pass"])
                s.sendmail(nc["from"] or nc["user"], [nc["to"]], msg.as_string())
        log("已发送通知邮件至：" + nc["to"])
        return True
    except Exception as e:
        log("发送通知邮件失败：" + str(e))
        return False


def check_disk_space(s):
    """检查备份盘剩余空间，过低则在日志中预警；返回 (free_gb, total_gb)。"""
    root = s.get("backup_root", "")
    if not root:
        return None, None
    try:
        total, _used, free = shutil.disk_usage(root)
    except Exception as e:
        log("无法获取磁盘空间（%s）：%s" % (root, e))
        return None, None
    free_gb = free / GB
    total_gb = total / GB
    if free_gb < DISK_WARN_FREE_GB:
        log("⚠ 磁盘空间预警：备份盘 %s 剩余 %.1f GB（低于阈值 %.0f GB），请尽快清理。"
            % (root, free_gb, DISK_WARN_FREE_GB))
    return free_gb, total_gb


def show_tasks():
    if not ensure_windows():
        return
    for name in (TASK_DAILY, TASK_ONCE):
        rc, out, err = run_schtasks(["schtasks", "/query", "/tn", name])
        if rc == 0:
            print("任务存在：%s" % name)
            if out.strip():
                print(out.strip())
        else:
            print("无任务：%s" % name)
    c = ask("是否删除这些定时任务？(y/n)：").strip().lower()
    if c == "y":
        for name in (TASK_DAILY, TASK_ONCE):
            run_schtasks(["schtasks", "/delete", "/tn", name, "/f"])
        log("已尝试删除定时任务。")


# ---------------- 菜单模式 ----------------
def menu_login(cfg):
    aid = ask("请输入 Apple ID（邮箱）：").strip()
    if not aid:
        return
    if not valid_apple_id(aid):
        print("Apple ID 格式不对：需为邮箱，且不含空格、引号，不得以 - 开头。")
        return
    sec = "account_" + sanitize_folder(aid)
    if cfg.has_section(sec):
        print("该账号已存在，将更新其配置。")
    else:
        cfg.add_section(sec)
    cfg[sec]["apple_id"] = aid
    default_folder = sanitize_folder(aid)
    folder = ask("该账号的子文件夹名（留空则用 %s）：" % default_folder).strip()
    # 留空沿用默认子文件夹名（与上方提示文案一致）；非空则校验其合法性
    cfg[sec]["folder"] = sanitize_folder(aid) if not folder else safe_folder(folder, aid)
    save_config(cfg)
    acc = {"id": sec, "apple_id": aid, "folder": cfg[sec]["folder"]}
    do_login(acc, cfg)


def menu_manage(cfg):
    accs = get_accounts(cfg)
    if not accs:
        print("暂无账号。")
        return
    print("当前账号：")
    for i, a in enumerate(accs, 1):
        where = ("备份根目录" if not a["folder"] else "子文件夹 " + a["folder"])
        print("  %d. %s  ->  %s" % (i, a["apple_id"], where))
    print("  d. 删除某个账号配置（仅删配置，不删已下载照片）")
    print("  r. 返回")
    c = ask("选择：").strip().lower()
    if c == "d":
        idx = ask("输入要删除的号码：").strip()
        i = parse_index(idx, len(accs))
        if i is None:
            print("输入无效。")
            return
        try:
            aid = accs[i]["apple_id"]
            cfg.remove_section(accs[i]["id"])
            save_config(cfg)
            log("已删除账号配置：" + aid)
        except Exception as e:
            log("删除失败：" + str(e))


def menu_backup(cfg):
    s = cfg["settings"]
    print("当前备份根目录：" + s["backup_root"])
    new = ask("输入新的备份根目录（留空不变）：").strip()
    if new:
        try:
            os.makedirs(new, exist_ok=True)
            s["backup_root"] = new
            save_config(cfg)
            log("备份根目录已改为：" + new)
        except Exception as e:
            print("创建目录失败：" + str(e))


def parse_time(s):
    try:
        if ":" not in s:
            return False, ""
        h, m = s.split(":")
        h = int(h)
        m = int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return True, "%02d:%02d" % (h, m)
    except Exception:
        pass
    return False, ""


def menu_full(cfg):
    accs = get_accounts(cfg)
    if not accs:
        print("请先添加账号。")
        return
    print("选择要全量下载的账号（输入号码，逗号分隔；直接回车=全部）：")
    for i, a in enumerate(accs, 1):
        print("  %d. %s" % (i, a["apple_id"]))
    sel = ask("选择：").strip()
    if sel == "":
        chosen = accs
    else:
        idxs = [x.strip() for x in sel.split(",") if x.strip()]
        chosen = []
        invalid = []
        for x in idxs:
            i = parse_index(x, len(accs))
            if i is None:
                invalid.append(x)
            else:
                chosen.append(accs[i])
        if invalid:
            print("以下序号无效，已忽略：%s" % "、".join(invalid))
        if not chosen:
            print("选择无效。")
            return
    ids = [a["apple_id"] for a in chosen]
    print("已选：%s" % "、".join(ids))
    when = ask("何时开始？输入 N 立即开始，或输入时间如 23:30 定时开始：").strip().lower()
    if when in ("n", "now", ""):
        for acc in chosen:
            sync_one(acc, cfg, "full", interactive=True)
    else:
        ok, hhmm = parse_time(when)
        if not ok:
            print("时间格式不对，已取消。")
            return
        schedule_once(hhmm, ids)


def menu_sync_now(cfg):
    accs = get_accounts(cfg)
    if not accs:
        print("请先添加账号。")
        return
    print("立即增量同步所有账号（已下载满 %s 张即停）..." % INCREMENTAL_UNTIL)
    for acc in accs:
        sync_one(acc, cfg, "incremental", interactive=True)


def menu_schedule(cfg):
    when = ask("每日自动同步的时间？（输入 HH:MM，如 21:00）：").strip()
    ok, hhmm = parse_time(when)
    if not ok:
        print("时间格式不对。")
        return
    schedule_daily(hhmm)


def main_menu():
    cfg = load_config()
    while True:
        print("\n========== iCloud 照片同步（多账号）==========")
        print("1. 登录 / 添加账号")
        print("2. 管理账号（查看 / 删除）")
        print("3. 设置备份地址")
        print("4. 全量下载（可选时间）")
        print("5. 立即同步一次（增量）")
        print("6. 设置每日自动同步（可选时间）")
        print("7. 查看 / 取消定时任务")
        print("8. 退出")
        c = ask("请选择（1-8）：").strip()
        if c == "1":
            menu_login(cfg)
        elif c == "2":
            menu_manage(cfg)
        elif c == "3":
            menu_backup(cfg)
        elif c == "4":
            menu_full(cfg)
        elif c == "5":
            menu_sync_now(cfg)
        elif c == "6":
            menu_schedule(cfg)
        elif c == "7":
            show_tasks()
        elif c == "8":
            print("再见。")
            break
        else:
            print("请输入 1-8。")


def _user_at_terminal():
    """是否在有人操作的终端里（定时任务没有终端，绝不能等待输入）。"""
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(
        prog="sync_all.py",
        description="iCloud 照片同步工具（多账号 / 可定时）")
    parser.add_argument("--sync", action="store_true",
                        help="增量同步所有账号（供定时任务调用）")
    parser.add_argument("--full", action="store_true",
                        help="全量下载所有账号（可选 --accounts 指定）")
    parser.add_argument("--accounts",
                        help="指定账号（逗号分隔），配合 --full 使用")
    parser.add_argument("--menu", action="store_true",
                        help="显式打开交互菜单（默认不带参数即菜单）")
    parser.add_argument("--redact-log", action="store_true",
                        help="把 logs/sync.log 脱敏，便于分享/上传")
    args = parser.parse_args()

    if args.redact_log:
        sys.exit(redact_log())
    if args.sync or args.full:
        mode = "incremental" if args.sync else "full"
        accounts = args.accounts if args.full else None
        # --accounts 缺值：argparse 会直接报错并退出（退出码 2），杜绝静默全量
        rc = headless(mode, accounts)
        if rc == EXIT_NEED_LOGIN and _user_at_terminal():
            # 有人在电脑前：直接引导重新登录，不要让人自己翻菜单找登录入口。
            # 定时任务没有终端，不会走到这里，也就不会卡在等待输入。
            ans = ask("\n检测到登录状态失效。是否现在重新登录？[y/N] ")
            if ans.strip().lower() in ("y", "yes", "是"):
                cfg = load_config()
                for acc in get_accounts(cfg):
                    do_login(acc, cfg)
                log("登录完成，自动重新同步一次...")
                rc = headless(mode, accounts)
        sys.exit(rc)
    main_menu()
    sys.exit(EXIT_OK)


if __name__ == "__main__":
    main()
