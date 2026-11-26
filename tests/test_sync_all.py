# -*- coding: utf-8 -*-
"""P0 测试基线：钉住 sync_all 的核心校验与成败判定行为。

背景：本次要把 sync_one() 的成败判定从"文件数增减（delta）"改为
"文件名集合差集"。改动前先给现有行为建一组回归测试，改完再跑一遍：
- 通过 -> 说明改动没有破坏既有语义；
- 失败 -> 立即暴露回归，不至于像上次那样靠 CI 变红才发现。

覆盖重点（都是备份工具里"错了会静默出错"的地方）：
  1. parse_index   ：必须拒绝 0/负数/越界，否则"输入 0 选中最后一个"
  2. valid_apple_id：Apple ID 会进 argv 与 schtasks 命令串，需挡住注入字符
  3. safe_folder   ：空串=直接放备份根目录（老配置语义），None 才回退默认名
  4. count_files   ：遍历失败必须返回 None，绝不能返回部分计数
  5. sync_one      ：delta>0 / ==0 / <0 与 icloudpd 异常码 的判定
"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sync_all  # noqa: E402


# ---------------------------------------------------------------- parse_index
def test_parse_index_converts_one_based_to_zero_based():
    assert sync_all.parse_index("1", 3) == 0
    assert sync_all.parse_index("3", 3) == 2


def test_parse_index_rejects_zero():
    # 核心：int("0")-1 == -1，Python 会把它当成最后一个元素，
    # 会变成"输入 0 却删掉/选中最后一个账号"的静默误操作。
    assert sync_all.parse_index("0", 3) is None


def test_parse_index_rejects_negative():
    assert sync_all.parse_index("-1", 3) is None
    assert sync_all.parse_index("-2", 3) is None


def test_parse_index_rejects_out_of_range():
    assert sync_all.parse_index("4", 3) is None
    assert sync_all.parse_index("999", 3) is None


def test_parse_index_rejects_non_numeric():
    assert sync_all.parse_index("abc", 3) is None
    assert sync_all.parse_index("", 3) is None
    assert sync_all.parse_index("  ", 3) is None


def test_parse_index_tolerates_whitespace():
    assert sync_all.parse_index(" 2 ", 3) == 1


# ------------------------------------------------------------ valid_apple_id
def test_valid_apple_id_accepts_normal_emails():
    assert sync_all.valid_apple_id("a@b.com") is True
    assert sync_all.valid_apple_id("someone@qq.com") is True


@pytest.mark.parametrize("bad", [
    "",                 # 空
    "abc",              # 没有 @
    "a@b@c.com",        # 多个 @
    "-a@b.com",         # 以 - 开头，会被 argparse 当选项
    "a b@c.com",        # 空格
    "a\tb@c.com",       # 制表符
    'a"b@c.com',        # 双引号，破坏 schtasks 引号嵌套
    "a'b@c.com",        # 单引号
    "a\\b@c.com",       # 反斜杠
    "a;b@c.com",        # 命令分隔
    "a|b@c.com",        # 管道
    "a&b@c.com",        # 后台执行
    " a@b.com",         # 前后空白
    "a@b.com ",
])
def test_valid_apple_id_rejects_injection_chars(bad):
    assert sync_all.valid_apple_id(bad) is False


# ----------------------------------------------------------- sanitize_folder
def test_sanitize_folder_strips_at_and_dot():
    assert sync_all.sanitize_folder("a@b.com") == "abcom"


def test_sanitize_folder_lowercases():
    assert sync_all.sanitize_folder("A@B.COM") == "abcom"


def test_sanitize_folder_replaces_unsafe_chars():
    assert sync_all.sanitize_folder("a b!@c") == "a_b_c"


# --------------------------------------------------------------- safe_folder
def test_safe_folder_empty_string_keeps_backup_root_semantics():
    # 关键语义：folder 为空串 = 照片直接放备份根目录（老配置常见写法）。
    # 若被"补默认值"替换成子文件夹名，会导致全部照片被重新下载到新目录。
    assert sync_all.safe_folder("", "someone@example.com") == ""


def test_safe_folder_whitespace_only_becomes_empty():
    assert sync_all.safe_folder("   ", "someone@example.com") == ""


def test_safe_folder_none_falls_back_to_default_name():
    # 只有键缺失（None）才回退为默认子文件夹名
    assert sync_all.safe_folder(None, "someone@example.com") == "someoneexamplecom"


def test_safe_folder_accepts_relative_nested_path():
    assert sync_all.safe_folder("a/b", "someone@example.com") == os.path.join("a", "b")


def test_safe_folder_rejects_windows_absolute_path():
    # Windows 绝对路径必须回退（防止照片写到备份根目录之外）
    assert sync_all.safe_folder("C:\\Windows", "someone@example.com") == "someoneexamplecom"


def test_safe_folder_rejects_posix_absolute_path():
    # 期望：POSIX 绝对路径同样应回退为默认子文件夹名
    assert sync_all.safe_folder("/etc/passwd", "someone@example.com") == "someoneexamplecom"


def test_safe_folder_rejects_parent_traversal():
    assert sync_all.safe_folder("../evil", "someone@example.com") == "someoneexamplecom"
    assert sync_all.safe_folder("a/../b", "someone@example.com") == "someoneexamplecom"


# --------------------------------------------------------------- count_files
def test_count_files_counts_files_and_bytes_recursively(tmp_path):
    (tmp_path / "a.txt").write_text("12345")      # 5 字节
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("12")             # 2 字节
    assert sync_all.count_files(str(tmp_path)) == (2, 7)


def test_count_files_empty_directory(tmp_path):
    assert sync_all.count_files(str(tmp_path)) == (0, 0)


def test_count_files_missing_directory_returns_none(tmp_path):
    # 目录丢失不能当成空目录，否则"失败"会被算成"有新照片"
    assert sync_all.count_files(str(tmp_path / "nope")) is None


# ----------------------------------------------------------------- list_files
def test_list_files_returns_relative_paths(tmp_path):
    (tmp_path / "a.txt").write_text("1")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("12")
    assert sync_all.list_files(str(tmp_path)) == {"a.txt", os.path.join("sub", "b.txt")}


def test_list_files_empty_directory(tmp_path):
    assert sync_all.list_files(str(tmp_path)) == set()


def test_list_files_missing_directory_returns_none(tmp_path):
    assert sync_all.list_files(str(tmp_path / "nope")) is None


# ---------------------------------------------------------- account_directory
def test_account_directory_with_folder():
    assert sync_all.account_directory(
        {"backup_root": "/root"}, {"folder": "sub"}) == os.path.join("/root", "sub")


def test_account_directory_empty_folder_uses_backup_root():
    assert sync_all.account_directory({"backup_root": "/root"}, {"folder": ""}) == "/root"


# ------------------------------------------------------------------- base_cmd
def test_base_cmd_includes_domain_when_set():
    cmd = sync_all.base_cmd({"tool": "icloudpd", "domain": "cn", "cookie_dir": "/ck"},
                            "a@b.com", "/dir")
    assert "--domain" in cmd and "cn" in cmd


def test_base_cmd_omits_domain_when_empty():
    # 空 domain 是合法值（非中国大陆，交给 icloudpd 默认区域），不能被写回 cn
    cmd = sync_all.base_cmd({"tool": "icloudpd", "domain": "", "cookie_dir": "/ck"},
                            "a@b.com", "/dir")
    assert "--domain" not in cmd


# -------------------------------------------------- sync_one：成败判定（核心）
def _cfg(root):
    return {"settings": {"tool": "fake-tool",
                         "cookie_dir": os.path.join(str(root), "ck"),
                         "backup_root": str(root),
                         "domain": "cn"}}


def _acc(folder=""):
    return {"id": "account_ci", "apple_id": "ci@example.com", "folder": folder}


def _isolate_logs(monkeypatch):
    """测试期间停掉日志输出，避免污染真实 logs/sync.log。

    注意：不要改成"把 LOGDIR 指到被统计的目录"——那样 log() 写入的
    sync.log 会被 count_files 数进去，使 delta 判定失真（曾导致
    "文件减少"用例误判为成功）。
    """
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)


def test_sync_one_ok_when_files_added(tmp_path, monkeypatch):
    _isolate_logs(monkeypatch)

    def fake_run(cmd, interactive):
        (tmp_path / "new.jpg").write_bytes(b"x" * 10)
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK


def test_sync_one_ok_when_already_up_to_date(tmp_path, monkeypatch):
    """重复点全量下载：delta==0 必须判成功，不能误报失败。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK


def test_sync_one_warns_when_files_vanish_during_run(tmp_path, monkeypatch):
    """运行期间文件数减少 -> 不再自动判失败，仅警告（自动模式下）。"""
    _isolate_logs(monkeypatch)
    (tmp_path / "gone.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "gone.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    # 文件消失不再导致 EXIT_FAIL；自动模式仅记录警告，返回 EXIT_OK
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK


def test_sync_one_detects_removal_even_when_total_unchanged(tmp_path, monkeypatch):
    """集合差集的核心价值：文件总数不变时，仍能发现"有文件消失"并报告。

    旧逻辑只比较文件总数：少了 1 个又多了 1 个，delta==0 会被判成功（假成功）。
    新逻辑用集合差集，同时得到"新增"与"消失"两个集合，能发现消失；
    但"消失"不再自动判失败，而是警告 + 由用户决定是否重新下载，故返回 EXIT_OK。
    """
    _isolate_logs(monkeypatch)
    (tmp_path / "old.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "old.jpg"))
        (tmp_path / "new.jpg").write_bytes(b"y" * 10)
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    # 总数前后都是 1，但内容变了：old.jpg 消失、new.jpg 新增 -> 不再判失败
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK


def test_sync_one_re_downloads_when_user_confirms_removal(tmp_path, monkeypatch):
    """交互模式下，若用户确认重新下载，run_icloudpd 应被再次调用。"""
    _isolate_logs(monkeypatch)
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    calls = {"n": 0}

    def fake_run(cmd, interactive):
        calls["n"] += 1
        if calls["n"] == 1:
            os.remove(os.path.join(str(tmp_path), "a.jpg"))  # 模拟运行期间被删
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    monkeypatch.setattr("builtins.input", lambda *a: "y")  # 用户确认重下
    res = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)
    assert calls["n"] == 2, "应调用两次：首次 + 用户确认后的重新下载"
    assert res == sync_all.EXIT_OK


def test_sync_one_no_redownload_when_user_declines(tmp_path, monkeypatch):
    """交互模式下，若用户拒绝重新下载，run_icloudpd 只调用一次。"""
    _isolate_logs(monkeypatch)
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    calls = {"n": 0}

    def fake_run(cmd, interactive):
        calls["n"] += 1
        if calls["n"] == 1:
            os.remove(os.path.join(str(tmp_path), "a.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    monkeypatch.setattr("builtins.input", lambda *a: "n")  # 用户拒绝
    res = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)
    assert calls["n"] == 1, "用户拒绝后不应再次调用 run_icloudpd"
    assert res == sync_all.EXIT_OK


def test_sync_one_fail_when_icloudpd_broken(tmp_path, monkeypatch):
    """找不到 icloudpd / 超时 / 异常：即使 delta>0 也必须判失败。"""
    _isolate_logs(monkeypatch)

    def fake_run(cmd, interactive):
        (tmp_path / "new.jpg").write_bytes(b"x" * 10)
        return 1.0, -1

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_FAIL


def test_sync_one_fail_when_before_listing_fails(tmp_path, monkeypatch):
    """同步前"列出文件"失败（返回 None）-> 不能拿来判定成败，必须判失败。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    monkeypatch.setattr(sync_all, "list_files", lambda root: None)
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_FAIL


def test_sync_one_fail_when_after_listing_fails(tmp_path, monkeypatch):
    """同步后"列出文件"失败 -> 同样必须判失败。"""
    _isolate_logs(monkeypatch)
    calls = {"n": 0}

    def fake_list(root):
        calls["n"] += 1
        return None if calls["n"] > 1 else set()

    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    monkeypatch.setattr(sync_all, "list_files", fake_list)
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_FAIL


def test_incremental_mode_adds_until_found_flag(tmp_path, monkeypatch):
    """增量模式必须带 --until-found，且值来自常量（不能写死）。

    目录用 pytest 的 tmp_path（可写、干净），不要直接统计系统 /tmp：
    否则在 Linux 上 /tmp 含不可读的系统子目录，list_files 会抛
    PermissionError 而提前返回，桩函数不被调用导致断言失败（CI 变红）。
    """
    seen = {}

    def fake_run(cmd, interactive):
        seen["cmd"] = cmd
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    sync_all.sync_one(_acc(), _cfg(tmp_path), "incremental", False)
    cmd = seen["cmd"]
    assert "--until-found" in cmd
    assert sync_all.INCREMENTAL_UNTIL in cmd


# ------------------------------------------------------- 编码修复（回归保护）
def test_source_has_utf8_stdout_guard():
    """保护 Windows CI 修复：脚本顶部须有 stdout/stderr 的 utf-8 兜底。

    该修复解决：en-US Windows runner 管道 stdout 为 cp1252 时，
    打印中文菜单触发 UnicodeEncodeError 导致进程崩溃（CI 全红）。
    """
    src = open(os.path.join(ROOT, "sync_all.py"), encoding="utf-8").read()
    # 修复以模块级代码存在（位于 import 之后、任何打印之前），在 import 阶段即生效，
    # 因此只要落在文件开头区段即可；窗口放宽到 3000 字符以容纳长文档串与 import。
    head = src[:3000]
    assert "reconfigure" in head, "顶部缺少 sys.stdout.reconfigure 兜底"
    assert 'encoding="utf-8"' in head


def test_menu_exits_zero_under_cp1252_stdout():
    """端到端回归：管道 stdout 强制为 cp1252 时，菜单仍须正常退 0。"""
    import subprocess

    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    p = subprocess.run([sys.executable, "sync_all.py"], cwd=ROOT,
                       input=b"8\n", capture_output=True, env=env, timeout=180)
    err = p.stderr.decode("utf-8", "replace")
    assert "UnicodeEncodeError" not in err, err
    assert p.returncode == 0, err


# ----------------------------------------- "需关注"标记（文件消失）
def test_sync_one_writes_attention_marker_on_removal(tmp_path, monkeypatch):
    """自动模式下文件消失：写 NEEDS_ATTENTION 标记，且不自动判失败。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "gone.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "gone.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    res = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False)
    assert res == sync_all.EXIT_OK
    marker = os.path.join(str(tmp_path / "logs"), "NEEDS_ATTENTION.flag")
    assert os.path.isfile(marker)
    d = json.load(open(marker, encoding="utf-8"))
    assert "ci@example.com" in d and d["ci@example.com"]


def test_sync_one_no_reprompt_same_removal(tmp_path, monkeypatch):
    """同一批消失第二次同步不再弹询问（确认后不重复打扰）。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    calls = {"input": 0}

    def fake_input(*a):
        calls["input"] += 1
        return "n"

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "a.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    monkeypatch.setattr("builtins.input", fake_input)
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)   # 第一次：应弹一次
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)   # 第二次：同批，不再弹
    assert calls["input"] == 1, "同一批消失不应重复询问"


def test_sync_one_clears_marker_after_redownload(tmp_path, monkeypatch):
    """交互确认重新下载补齐后，清除该账号的需关注标记。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        p = os.path.join(str(tmp_path), "a.jpg")
        if os.path.isfile(p):
            os.remove(p)              # 第一次：删掉
        else:
            open(p, "wb").write(b"x" * 10)   # 用户确认重下：补回
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)
    marker = os.path.join(str(tmp_path / "logs"), "NEEDS_ATTENTION.flag")
    d = json.load(open(marker, encoding="utf-8")) if os.path.isfile(marker) else {}
    assert "ci@example.com" not in d, "补齐后标记应被清除"


def test_sync_one_second_trigger_reprompts(tmp_path, monkeypatch):
    """不同批次消失（第二次触发）应再次弹询问。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    (tmp_path / "b.jpg").write_bytes(b"x" * 10)
    calls = {"input": 0}

    def fake_input(*a):
        calls["input"] += 1
        return "n"

    def fake_run_factory(target):
        def _run(cmd, interactive):
            os.remove(os.path.join(str(tmp_path), target))
            return 1.0, 0
        return _run

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run_factory("a.jpg"))
    sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)   # 第一次：a 消失
    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run_factory("b.jpg"))
    sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)   # 第二次：b 消失（不同批次）
    assert calls["input"] == 2, "不同批次消失应再次询问"


def test_redact_log_masks_drive_path(tmp_path, monkeypatch):
    """脱敏应把 Windows 盘符绝对路径（含备份盘）也抹掉，消除残留泄露。"""
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sync_all, "LOGDIR", str(logs))
    p = os.path.join(str(logs), "sync.log")
    with open(p, "w", encoding="utf-8") as f:
        f.write("Apple ID a@b.com 备份目录 E:\\MyBackup\\IMG.jpg 用户 C:\\Users\\testuser\\x\n")
    sync_all.redact_log()
    txt = open(p, encoding="utf-8").read()
    assert "***@***" in txt          # 邮箱被抹掉
    assert "E:\\***" in txt          # 盘符绝对路径被抹掉
    assert "MyBackup" not in txt     # 备份目录名不残留
    assert "testuser" not in txt     # 系统用户名不残留


# ----------------------------------------------- auto_delete / argparse
def test_base_cmd_adds_auto_delete_flag():
    s = {"tool": "t", "domain": "cn", "cookie_dir": "ck"}
    assert "--auto-delete" not in sync_all.base_cmd(s, "a@b.com", "d", auto_delete=False)
    assert "--auto-delete" in sync_all.base_cmd(s, "a@b.com", "d", auto_delete=True)


def test_get_accounts_reads_auto_delete():
    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    cfg["settings"]["auto_delete"] = "true"
    cfg.add_section("account_a")
    cfg["account_a"]["apple_id"] = "a@b.com"
    accs = sync_all.get_accounts(cfg)
    assert accs and accs[0]["auto_delete"] is True


def test_sync_one_auto_delete_skips_marker(tmp_path, monkeypatch):
    """auto_delete 开启时，消失被当作预期镜像删除，不写需关注标记。"""
    _isolate_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "gone.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "gone.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    acc = _acc()
    acc["auto_delete"] = True
    res = sync_all.sync_one(acc, _cfg(tmp_path), "full", False)
    assert res == sync_all.EXIT_OK
    marker = os.path.join(str(tmp_path / "logs"), "NEEDS_ATTENTION.flag")
    assert not os.path.isfile(marker), "auto_delete 开启时不应写需关注标记"


def test_argparse_accounts_without_value_exits_nonzero(monkeypatch):
    """--full --accounts 缺值：argparse 直接报错退出（非零），杜绝静默全量。"""
    import sys
    monkeypatch.setattr(sys, "argv", ["sync_all.py", "--full", "--accounts"])
    with pytest.raises(SystemExit) as exc:
        sync_all.main()
    assert exc.value.code != 0


# ------------------------------------------ D 增强：通知 / 日志轮转 / 磁盘预警
def test_get_notify_cfg_disabled_by_default():
    import configparser
    cfg = configparser.ConfigParser()
    nc = sync_all.get_notify_cfg(cfg)
    assert nc["enabled"] is False


def test_send_notify_skips_when_disabled(monkeypatch):
    import configparser
    cfg = configparser.ConfigParser()   # 无 [notify]，默认禁用
    def boom(*a, **k):
        raise AssertionError("禁用时不应调用 SMTP")
    monkeypatch.setattr(sync_all.smtplib, "SMTP_SSL", boom)
    monkeypatch.setattr(sync_all.smtplib, "SMTP", boom)
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)
    assert sync_all.send_notify("主题", "正文", cfg) is False


def test_send_notify_skips_when_incomplete(monkeypatch):
    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("notify")
    cfg["notify"]["enabled"] = "true"   # 开启但缺 host/user/pass/to
    def boom(*a, **k):
        raise AssertionError("配置不完整不应调用 SMTP")
    monkeypatch.setattr(sync_all.smtplib, "SMTP_SSL", boom)
    monkeypatch.setattr(sync_all.smtplib, "SMTP", boom)
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)
    assert sync_all.send_notify("主题", "正文", cfg) is False


def test_send_notify_sends_via_ssl(monkeypatch):
    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("notify")
    cfg["notify"]["enabled"] = "true"
    cfg["notify"]["smtp_host"] = "smtp.example.com"
    cfg["notify"]["smtp_port"] = "465"
    cfg["notify"]["smtp_security"] = "ssl"
    cfg["notify"]["smtp_user"] = "me@example.com"
    cfg["notify"]["smtp_pass"] = "app-pass"
    cfg["notify"]["from"] = "me@example.com"
    cfg["notify"]["to"] = "you@example.com"

    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, *a):
            return None

        def sendmail(self, frm, to, msg):
            sent["frm"] = frm
            sent["to"] = to
            sent["msg"] = msg

    monkeypatch.setattr(sync_all.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)
    assert sync_all.send_notify("主题", "正文", cfg) is True
    assert sent["to"] == ["you@example.com"]
    assert "To: you@example.com" in sent["msg"]


def test_check_disk_space_low_triggers_warning(monkeypatch):
    captured = []
    monkeypatch.setattr(sync_all, "log", lambda m: captured.append(m))
    monkeypatch.setattr(
        sync_all.shutil, "disk_usage",
        lambda p: (100 * sync_all.GB, 99 * sync_all.GB, 1 * sync_all.GB))  # 仅剩 1GB
    free_gb, total_gb = sync_all.check_disk_space({"backup_root": "C:\\x"})
    assert free_gb == 1.0
    assert any("磁盘空间预警" in m for m in captured)


def test_log_rotation_renames_when_exceeds_threshold(monkeypatch):
    import tempfile
    d = tempfile.mkdtemp()
    monkeypatch.setattr(sync_all, "LOGDIR", d)
    monkeypatch.setattr(sync_all, "LOG_MAX_SIZE_MB", 0.000001)  # 任意内容都触发
    p = os.path.join(d, "sync.log")
    with open(p, "w", encoding="utf-8") as f:
        f.write("hello\n")
    sync_all._maybe_rotate_log()
    assert os.path.isfile(p + ".1"), "超过阈值后应轮转为 sync.log.1"
    assert not os.path.isfile(p), "原 sync.log 应被移走"


def test_headless_notifies_on_failure(monkeypatch):
    """headless 在某账号失败时，应触发通知邮件并仍以退出码 1 收尾。"""
    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    cfg["settings"]["backup_root"] = "C:\\x"
    cfg.add_section("account_a")
    cfg["account_a"]["apple_id"] = "a@b.com"
    monkeypatch.setattr(sync_all, "load_config", lambda: cfg)
    monkeypatch.setattr(
        sync_all, "get_accounts",
        lambda c: [{"id": "account_a", "apple_id": "a@b.com",
                    "folder": "", "auto_delete": False}])
    monkeypatch.setattr(sync_all, "sync_one", lambda *a, **k: sync_all.EXIT_FAIL)
    monkeypatch.setattr(sync_all, "check_disk_space", lambda *a, **k: (99.0, 100.0))
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)
    sent = {}

    def fake_send(subject, body, c):
        sent["subject"] = subject
        return True

    monkeypatch.setattr(sync_all, "send_notify", fake_send)
    rc = sync_all.headless("incremental", None)
    assert rc == sync_all.EXIT_FAIL
    assert "subject" in sent, "失败时应当触发通知"
    assert "失败" in sent["subject"]


# ------------------------------------------ 结果提示语 / 新增体积显示
def _collect_logs(monkeypatch):
    """把日志文字收集到列表，便于断言文案，同时不污染真实 sync.log。"""
    lines = []
    monkeypatch.setattr(sync_all, "log",
                        lambda *a, **k: lines.append(str(a[0]) if a else ""))
    return lines


def test_pure_deletion_with_auto_delete_says_deleted(tmp_path, monkeypatch):
    """纯删除（无新增）+ 镜像模式：结果须说明是删除，不能误报登录过期。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "gone.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "gone.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    acc = _acc()
    acc["auto_delete"] = True
    assert sync_all.sync_one(acc, _cfg(tmp_path), "full", False) == sync_all.EXIT_OK
    text = "\n".join(lines)
    assert "镜像删除 1 个文件" in text
    assert "登录凭证已过期" not in text


def test_pure_deletion_without_auto_delete_says_attention(tmp_path, monkeypatch):
    """纯删除 + 未开镜像：结果须指向需关注标记，不能误报登录过期。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "gone.jpg").write_bytes(b"x" * 10)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "gone.jpg"))
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK
    text = "\n".join(lines)
    assert "需关注标记" in text
    assert "登录凭证已过期" not in text


def test_no_change_message_is_neutral(tmp_path, monkeypatch):
    """完全无变化时，提示语应是中性描述，不再像故障告警。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK
    text = "\n".join(lines)
    assert "本次无变化" in text
    assert "或登录凭证已过期需重新登录" not in text


def test_added_size_never_shows_negative_sign(tmp_path, monkeypatch):
    """删掉大文件、只加小文件时，新增体积须为正，不能出现 +-70.5MB 这类数字。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LOGDIR", str(tmp_path / "logs"))
    (tmp_path / "big.jpg").write_bytes(b"x" * 100000)

    def fake_run(cmd, interactive):
        os.remove(os.path.join(str(tmp_path), "big.jpg"))
        (tmp_path / "small.jpg").write_bytes(b"y" * 10)
        return 1.0, 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    acc = _acc()
    acc["auto_delete"] = True
    assert sync_all.sync_one(acc, _cfg(tmp_path), "full", False) == sync_all.EXIT_OK
    text = "\n".join(lines)
    assert "本次新增1个" in text
    assert "+-" not in text


# ------------------------------------------ 登录失效：不再静默当成"没新照片"
def _fake_dropout(monkeypatch, code=1, output=""):
    """模拟 icloudpd 掉线：非零退出码 + 指定的报错输出。"""
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, code))
    monkeypatch.setattr(sync_all, "LAST_ICLOUDPD_OUTPUT", output)


def test_dropout_is_not_reported_as_success(tmp_path, monkeypatch):
    """退出码 1 + 认证报错：必须判为需要登录，不能写成"无变化/成功"。"""
    lines = _collect_logs(monkeypatch)
    _fake_dropout(monkeypatch, 1, "Two-factor authentication required")
    rc = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False)
    assert rc == sync_all.EXIT_NEED_LOGIN
    text = "\n".join(lines)
    assert "重新登录" in text
    assert "--menu" in text
    assert "Two-factor authentication required" in text
    assert "本次无变化" not in text


def test_dropout_without_output_still_needs_login(tmp_path, monkeypatch):
    """11/24、11/25 实测情形：退出码 1、无输出、零变化，也要提示登录。"""
    lines = _collect_logs(monkeypatch)
    _fake_dropout(monkeypatch, 1, "")
    rc = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False)
    assert rc == sync_all.EXIT_NEED_LOGIN
    assert "重新登录" in "\n".join(lines)


def test_plain_network_failure_is_not_labeled_login(tmp_path, monkeypatch):
    """有部分下载 + 纯网络报错：按普通失败处理，不冒充登录过期。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LAST_ICLOUDPD_OUTPUT", "Network unreachable")

    def fake_run(cmd, interactive):
        (tmp_path / "new.jpg").write_bytes(b"x" * 10)
        return 1.0, 1

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    rc = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False)
    assert rc == sync_all.EXIT_FAIL
    text = "\n".join(lines)
    assert "退出码 1" in text
    assert "重新登录" not in text


def test_auth_words_in_successful_output_are_ignored(tmp_path, monkeypatch):
    """退出码 0 时，输出里出现"logged in"之类字样也不能误判成掉线。"""
    _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LAST_ICLOUDPD_OUTPUT", "Successfully logged in")
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK


def test_interactive_dropout_offers_login_and_retries(tmp_path, monkeypatch):
    """手动运行时掉线：询问并直接重新登录，然后自动补跑一次同步。"""
    lines = _collect_logs(monkeypatch)
    calls = {"run": 0, "login": 0}
    monkeypatch.setattr(sync_all, "LAST_ICLOUDPD_OUTPUT", "session expired")

    def fake_run(cmd, interactive):
        calls["run"] += 1
        return 1.0, 1 if calls["run"] == 1 else 0

    monkeypatch.setattr(sync_all, "run_icloudpd", fake_run)
    monkeypatch.setattr(sync_all, "ask", lambda p="": "y")
    monkeypatch.setattr(sync_all, "do_login",
                        lambda a, c: calls.update(login=calls["login"] + 1))
    rc = sync_all.sync_one(_acc(), _cfg(tmp_path), "full", True)
    assert rc == sync_all.EXIT_OK
    assert calls["login"] == 1
    assert calls["run"] == 2
    assert "登录完成，自动重新同步一次" in "\n".join(lines)


def test_headless_dropout_returns_need_login_and_notifies(tmp_path, monkeypatch):
    """定时任务里掉线：退出码为 3，通知邮件写明"需要重新登录"。"""
    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    cfg["settings"]["backup_root"] = str(tmp_path)
    cfg.add_section("account_a")
    cfg["account_a"]["apple_id"] = "a@b.com"
    monkeypatch.setattr(sync_all, "load_config", lambda: cfg)
    monkeypatch.setattr(
        sync_all, "get_accounts",
        lambda c: [{"id": "account_a", "apple_id": "a@b.com",
                    "folder": "", "auto_delete": False}])
    monkeypatch.setattr(sync_all, "sync_one",
                        lambda *a, **k: sync_all.EXIT_NEED_LOGIN)
    monkeypatch.setattr(sync_all, "check_disk_space", lambda *a, **k: (99.0, 100.0))
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)
    sent = {}

    def fake_send(subject, body, c):
        sent["subject"] = subject
        sent["body"] = body
        return True

    monkeypatch.setattr(sync_all, "send_notify", fake_send)
    assert sync_all.headless("incremental", None) == sync_all.EXIT_NEED_LOGIN
    assert "重新登录" in sent["subject"]
    assert "--menu" in sent["body"]


def test_main_offers_login_when_user_at_terminal(monkeypatch):
    """有人在电脑前跑 --sync：掉线时直接引导登录并自动重跑，不静默退出。"""
    import sys
    calls = {"login": 0, "headless": 0}
    monkeypatch.setattr(sys, "argv", ["sync_all.py", "--sync"])
    monkeypatch.setattr(sync_all, "_user_at_terminal", lambda: True)
    monkeypatch.setattr(sync_all, "ask", lambda p="": "y")
    monkeypatch.setattr(sync_all, "load_config", lambda: {})
    monkeypatch.setattr(sync_all, "get_accounts",
                        lambda c: [{"apple_id": "a@b.com", "folder": ""}])
    monkeypatch.setattr(sync_all, "do_login",
                        lambda a, c: calls.update(login=calls["login"] + 1))
    monkeypatch.setattr(sync_all, "log", lambda *a, **k: None)

    def fake_headless(mode, accounts):
        calls["headless"] += 1
        return (sync_all.EXIT_NEED_LOGIN if calls["headless"] == 1
                else sync_all.EXIT_OK)

    monkeypatch.setattr(sync_all, "headless", fake_headless)
    with pytest.raises(SystemExit) as exc:
        sync_all.main()
    assert exc.value.code == sync_all.EXIT_OK
    assert calls["login"] == 1
    assert calls["headless"] == 2


def test_main_does_not_prompt_when_no_terminal(monkeypatch):
    """定时任务无终端：只以非零退出码结束，绝不等待输入卡住。"""
    import sys
    monkeypatch.setattr(sys, "argv", ["sync_all.py", "--sync"])
    monkeypatch.setattr(sync_all, "_user_at_terminal", lambda: False)
    monkeypatch.setattr(sync_all, "headless",
                        lambda m, a: sync_all.EXIT_NEED_LOGIN)
    monkeypatch.setattr(sync_all, "ask",
                        lambda p="": pytest.fail("定时任务不应等待输入"))
    with pytest.raises(SystemExit) as exc:
        sync_all.main()
    assert exc.value.code == sync_all.EXIT_NEED_LOGIN


def test_zero_exit_with_internal_error_is_warned(tmp_path, monkeypatch):
    """实测：参数错也返回 0，只在输出里报错；日志必须让人看见。"""
    lines = _collect_logs(monkeypatch)
    monkeypatch.setattr(sync_all, "LAST_ICLOUDPD_OUTPUT",
                        "unrecognized arguments: --bad-flag\r\n")
    monkeypatch.setattr(sync_all, "run_icloudpd", lambda c, i: (1.0, 0))
    assert sync_all.sync_one(_acc(), _cfg(tmp_path), "full", False) == sync_all.EXIT_OK
    assert "输出里有错误提示" in "\n".join(lines)
