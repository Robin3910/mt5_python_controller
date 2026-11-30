"""导入编排的单测：校验目录、解析账号、进度记录、任务状态机。

跑法：
    python -m pytest test_import_service.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import import_service as svc  # noqa: E402
from import_dialog import ImportController, ImportTask  # noqa: E402


# ─────────────────────────────────────────────── 目录校验


def test_check_directory_empty(tmp_path: Path) -> None:
    res = svc.check_directory("")
    assert res["ok"] is False
    assert "请先选择" in res["message"]


def test_check_directory_missing(tmp_path: Path) -> None:
    res = svc.check_directory(str(tmp_path / "nope"))
    assert res["ok"] is False
    assert "目录不存在" in res["message"]


def test_check_directory_without_terminal(tmp_path: Path) -> None:
    res = svc.check_directory(str(tmp_path))
    assert res["ok"] is False
    assert "不是 MT5 安装目录" in res["message"]


def test_check_directory_ok(tmp_path: Path) -> None:
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    res = svc.check_directory(str(tmp_path))
    assert res["ok"] is True, res
    assert res["terminal"] == "terminal64.exe"
    assert res["suggested_name"] == tmp_path.name
    assert res["env_exists"] is False


def test_check_directory_reports_existing_client(tmp_path: Path) -> None:
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    (tmp_path / "node_client.exe").write_bytes(b"MZ")
    (tmp_path / ".env").write_text("MANAGER_WS_URL=ws://x/ws/node\n", encoding="utf-8")
    res = svc.check_directory(str(tmp_path))
    assert res["ok"] is True
    assert res["env_exists"] is True
    assert "已有 .env" in res["message"]
    assert "已有客户端" in res["message"]


# ─────────────────────────────────────────────── 账号解析


def test_typed_login_valid() -> None:
    assert svc.resolve_account("C:/x", "50231488") == (50231488, "")


def test_typed_login_invalid() -> None:
    with pytest.raises(Exception):
        svc.resolve_account("C:/x", "abc")


def test_typed_login_blank_reads_terminal(tmp_path: Path, monkeypatch) -> None:
    """留空时读终端当前登录号。"""
    monkeypatch.setattr(
        svc, "read_terminal_account", lambda d: {"login": 778899, "server": "srv-x"}
    )
    login, server = svc.resolve_account(str(tmp_path), "")
    assert login == 778899
    assert server == "srv-x"


def test_typed_login_not_logged_in(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(svc, "read_terminal_account", lambda d: {"login": 0})
    with pytest.raises(svc.ImportError_):
        svc.resolve_account(str(tmp_path), "")


# ─────────────────────────────────────────────── 摘要


def test_summarize_mentions_env_overwrite(tmp_path: Path) -> None:
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    (tmp_path / ".env").write_text("X=1\n", encoding="utf-8")
    req = svc.ImportRequest(
        directory=str(tmp_path), version="1.0.0", write_env=True, ws_url="ws://h/ws/node"
    )
    out = svc.summarize(req, login=42)
    assert out["ok"] is True
    assert out["env_exists"] is True
    assert "将整份覆盖" in out["text"]
    assert "MANAGER_WS_URL=ws://h/ws/node" in out["text"]


def test_summarize_without_env_write(tmp_path: Path) -> None:
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    req = svc.ImportRequest(directory=str(tmp_path), version="1.0.0", write_env=False)
    out = svc.summarize(req, login=42)
    assert "不写入 .env" in out["text"]


# ─────────────────────────────────────────────── 写 .env 的返回值契约


def test_write_env_result_returns_tuple(tmp_path: Path) -> None:
    """`ef.write_env` 返回 None，包一层后必须给回 (ok, msg) 二元组。"""
    ok, msg = svc._write_env_result(tmp_path, "A=1\n")
    assert ok is True
    assert isinstance(msg, str)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "A=1\n"


def test_write_env_result_reports_oserror(tmp_path: Path, monkeypatch) -> None:
    """写失败要给出可读原因，而不是抛异常。"""

    def boom(*_a, **_k):
        raise OSError("磁盘只读")

    monkeypatch.setattr(svc.ef, "write_env", boom)
    ok, msg = svc._write_env_result(tmp_path, "A=1\n")
    assert ok is False
    assert "磁盘只读" in msg


def test_run_import_write_env_does_not_unpack_none(tmp_path: Path, monkeypatch) -> None:
    """回归：确认导入时 `ok, msg = perform(...)` 收到 None 会炸。

    这里让 perform 原样返回被调函数的返回值（模拟 session.perform），
    确保 edit_env 分支拿到的是二元组而不是 None。
    """
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "node_client.exe").write_bytes(b"MZ")
    (pkg / ".env.example").write_text("BASE=1\n", encoding="utf-8")

    monkeypatch.setattr(svc.vs, "download_package", lambda *a, **k: None)
    monkeypatch.setattr(svc.vs, "verify_sha256", lambda *a, **k: True)

    def fake_extract(_zip, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for src in pkg.iterdir():
            (dest / src.name).write_bytes(src.read_bytes())
        return True, "ok"

    monkeypatch.setattr(svc, "extract_package", fake_extract)
    monkeypatch.setattr(svc, "require_binding", lambda _p: None)
    monkeypatch.setattr(svc, "read_algo_trading_allowed", lambda _d: True)

    def fake_apply(src, exe, backup=True):
        return True, "ok"

    monkeypatch.setattr(svc, "apply_package", fake_apply)

    # perform 原样返回 fn() 的结果——None 就会炸在这里
    def perform(action, cfg, fn, **kwargs):
        return fn()

    req = svc.ImportRequest(
        directory=str(tmp_path),
        version="1.0.0",
        account_raw="12345",
        write_env=True,
        ws_url="ws://h/ws/node",
    )
    result = svc.run_import(
        req,
        target=object(),
        perform=perform,
        enroll=lambda *a, **k: None,
        stop_for_install=lambda *a, **k: None,
        register=lambda *a, **k: None,
    )
    assert result.ok is True
    assert result.env_written is True
    assert (tmp_path / ".env").is_file()


def test_run_import_edit_env_returning_none_is_tolerated(
    tmp_path: Path, monkeypatch
) -> None:
    """回归：即使 edit_env 的被调函数返回 None，导入也不能炸。

    这是线上报的 "cannot unpack non-iterable NoneType object"：
    `ef.write_env` 返回 None，被 `ok, msg = perform(...)` 直接解包。
    """
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "node_client.exe").write_bytes(b"MZ")

    monkeypatch.setattr(svc.vs, "download_package", lambda *a, **k: None)
    monkeypatch.setattr(svc.vs, "verify_sha256", lambda *a, **k: True)
    monkeypatch.setattr(svc, "require_binding", lambda _p: None)
    monkeypatch.setattr(svc, "read_algo_trading_allowed", lambda _d: True)
    monkeypatch.setattr(svc, "apply_package", lambda *a, **k: (True, "ok"))

    def fake_extract(_zip, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for src in pkg.iterdir():
            (dest / src.name).write_bytes(src.read_bytes())
        return True, "ok"

    monkeypatch.setattr(svc, "extract_package", fake_extract)

    # 模拟旧的坏实现：写 .env 的被调函数返回 None
    def perform(action, cfg, fn, **kwargs):
        if action == "edit_env":
            fn()
            return None
        return fn()

    req = svc.ImportRequest(
        directory=str(tmp_path),
        version="1.0.0",
        account_raw="12345",
        write_env=True,
        ws_url="ws://h/ws/node",
    )
    result = svc.run_import(
        req,
        target=object(),
        perform=perform,
        enroll=lambda *a, **k: None,
        stop_for_install=lambda *a, **k: None,
        register=lambda *a, **k: None,
    )
    assert result.ok is True
    assert result.env_written is True


def test_as_pair_handles_none() -> None:
    """None 不能直接解包——这正是报错的根因。"""
    ok, msg = svc._as_pair(None, "部署")
    assert ok is True
    assert msg == "ok"


def test_as_pair_handles_tuple() -> None:
    assert svc._as_pair((True, "ok"), "部署") == (True, "ok")
    assert svc._as_pair((False, "磁盘满了"), "部署") == (False, "磁盘满了")


def test_as_pair_handles_bool() -> None:
    assert svc._as_pair(True, "部署") == (True, "ok")
    assert svc._as_pair(False, "部署")[0] is False


def test_as_pair_rejects_garbage() -> None:
    ok, msg = svc._as_pair("乱码", "部署")
    assert ok is False
    assert "无法识别" in msg


# ─────────────────────────────────────────────── 任务状态机


class _FakeBridge:
    """够 ImportController 用的最小假桥。"""

    def __init__(self, ready: bool = True) -> None:
        self.session = type("S", (), {"check": lambda self: None})()
        self.manager = type("M", (), {"stop_for_install": lambda self, d: None})()
        self.added: list = []
        self.ready = ready

    def version_target(self):
        import version_service as vs

        if not self.ready:
            # 没配后端地址：base 与 token 都空 -> target.ready 为 False
            return vs.BackendTarget("", "", "用户登录", "Authorization", None)
        return vs.BackendTarget("http://h", "tok", "用户登录", "Authorization", None)


def test_import_controller_versions_without_backend() -> None:
    ctrl = ImportController(_FakeBridge(ready=False))
    out = ctrl.versions()
    assert out["ok"] is False
    assert "后端地址" in out["error"]
    assert out["versions"] == []


# ─────────────────────────────────────────────── 版本自动选择（客户不选版本）


def test_pick_latest_prefers_current_published() -> None:
    """当前发布版本优先。"""
    versions = [
        {"version": "2.0.0", "sha256": "b"},
        {"version": "1.0.0", "sha256": "a"},
    ]
    assert ImportController._pick_latest(versions, "1.0.0") == {
        "version": "1.0.0",
        "sha256": "a",
    }


def test_pick_latest_falls_back_to_first_when_no_current() -> None:
    """后端没发布过任何版本时，用清单里的第一个（最新的）。"""
    versions = [
        {"version": "2.0.0", "sha256": "b"},
        {"version": "1.0.0", "sha256": "a"},
    ]
    assert ImportController._pick_latest(versions, "")["version"] == "2.0.0"


def test_pick_latest_falls_back_when_current_missing() -> None:
    """current 不在清单里（后端状态不一致）时退回清单第一个。"""
    versions = [{"version": "2.0.0", "sha256": "b"}]
    assert ImportController._pick_latest(versions, "9.9.9")["version"] == "2.0.0"


def test_pick_latest_empty_list() -> None:
    assert ImportController._pick_latest([], "1.0.0") == {}


def test_versions_endpoint_reports_selected_version(monkeypatch) -> None:
    """versions 接口要告诉前端用哪个版本 —— 前端不再让客户选。"""
    import version_service as vs

    items = [
        {"version": "2.0.0", "sha256": "b", "size": 10, "is_current": False},
        {"version": "1.0.0", "sha256": "a", "size": 20, "is_current": True},
    ]
    monkeypatch.setattr(vs, "fetch_available_versions", lambda *_a, **_k: (items, "1.0.0"))

    ctrl = ImportController(_FakeBridge())
    out = ctrl.versions()
    assert out["ok"] is True
    assert out["current"] == "1.0.0"
    assert out["selected"] == "1.0.0"
    # 已经解析好，导入时不必再打一次后端
    assert ctrl._latest == {"version": "1.0.0", "sha256": "a"}


def test_import_ignores_client_supplied_version(monkeypatch) -> None:
    """前端传什么版本都不作数 —— 一律用后端定的版本。"""
    import version_service as vs

    items = [{"version": "2.0.0", "sha256": "b", "size": 10, "is_current": True}]
    monkeypatch.setattr(vs, "fetch_available_versions", lambda *_a, **_k: (items, "2.0.0"))

    ctrl = ImportController(_FakeBridge())
    req = ctrl._build_request({"directory": "C:/x", "version": "0.0.1", "sha256": "zzz"})
    assert req.version == "2.0.0"
    assert req.sha256 == "b"


def test_import_without_any_version_fails_readably(monkeypatch) -> None:
    """后端一个安装包都没有时，要给可读错误而不是空版本一路走下去。"""
    import version_service as vs

    monkeypatch.setattr(vs, "fetch_available_versions", lambda *_a, **_k: ([], ""))
    ctrl = ImportController(_FakeBridge())
    with pytest.raises(svc.ImportError_) as exc:
        ctrl._latest_version()
    assert "客户端安装包" in str(exc.value)


def test_import_controller_task_lifecycle() -> None:
    ctrl = ImportController(_FakeBridge())
    task = ImportTask(task_id="t1")
    ctrl._tasks["t1"] = task

    ctrl._record("t1", svc.STEP_DOWNLOAD, "下载安装包", 0.3, "正在下载")
    ctrl._record("t1", svc.STEP_DOWNLOAD, "下载安装包", 0.6, "50%")

    snap = task.snapshot()
    assert snap["task_id"] == "t1"
    assert snap["done"] is False
    assert len(snap["steps"]) == 1
    assert snap["steps"][0]["pct"] == pytest.approx(0.6)
    assert snap["steps"][0]["status"] == "active"
    assert len(snap["log"]) == 2


def test_import_controller_finish_marks_failed_step() -> None:
    ctrl = ImportController(_FakeBridge())
    ctrl._tasks["t2"] = ImportTask(task_id="t2")
    ctrl._record("t2", svc.STEP_DEPLOY, "部署", 0.8, "x")
    ctrl._finish("t2", error="磁盘满了")

    snap = ctrl.task("t2").snapshot()
    assert snap["done"] is True
    assert snap["error"] == "磁盘满了"
    assert snap["steps"][0]["status"] == "failed"


def test_import_controller_active_task_guard() -> None:
    """同一时间只允许一个导入。"""
    ctrl = ImportController(_FakeBridge())
    ctrl._tasks["t3"] = ImportTask(task_id="t3")
    ctrl._active = "t3"
    out = ctrl.start({"directory": "C:/x"})
    assert out["ok"] is False
    assert "还在进行中" in out["error"]


def test_import_controller_progress_missing_task() -> None:
    ctrl = ImportController(_FakeBridge())
    assert ctrl.task("nope") is None


# ─────────────────────────────────────────────── 本机标签 vs 服务端节点名

def test_local_label_is_dirname_plus_login() -> None:
    """本机标签 = 目录名-账号ID。"""
    assert svc.local_label(r"C:\Program Files\MetaTrader 5", 8101) == "MetaTrader 5-8101"
    assert svc.local_label("/home/user/mt5-live", 42) == "mt5-live-42"


def test_local_label_falls_back_when_no_dir() -> None:
    assert svc.local_label("", 42) == "MT5-42"


def test_summarize_shows_local_label_and_server_side_name(tmp_path: Path) -> None:
    """摘要里两套名字都要说清楚：本机标签 + 服务器自动生成的节点名。"""
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    req = svc.ImportRequest(directory=str(tmp_path), version="1.0.0")
    out = svc.summarize(req, login=8101)
    assert f"本机标签：{tmp_path.name}-8101" in out["text"]
    assert "服务器节点名" in out["text"]
    assert "序号-账号ID" in out["text"]


def test_run_import_sets_local_label_and_leaves_server_name_alone(
    tmp_path: Path, monkeypatch,
) -> None:
    """导入后：本机标签 = 目录名-账号ID；申请节点时名字留空。

    名字留空，服务器才会按「序号-账号ID」自己生成节点名。
    """
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "node_client.exe").write_bytes(b"MZ")

    monkeypatch.setattr(svc.vs, "download_package", lambda *a, **k: None)
    monkeypatch.setattr(svc.vs, "verify_sha256", lambda *a, **k: True)
    monkeypatch.setattr(svc, "require_binding", lambda _p: None)
    monkeypatch.setattr(svc, "read_algo_trading_allowed", lambda _d: True)
    monkeypatch.setattr(svc, "apply_package", lambda *a, **k: (True, "ok"))

    def fake_extract(_zip, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for src in pkg.iterdir():
            (dest / src.name).write_bytes(src.read_bytes())
        return True, "ok"

    monkeypatch.setattr(svc, "extract_package", fake_extract)

    enrolled: list = []

    def enroll(cfg, login, server):
        enrolled.append((cfg.name, login, server))

    req = svc.ImportRequest(
        directory=str(tmp_path), version="1.0.0",
        account_raw="8101", write_env=False,
    )
    result = svc.run_import(
        req,
        target=object(),
        perform=lambda action, cfg, fn, **kwargs: fn(),
        enroll=enroll,
        stop_for_install=lambda *a, **k: None,
        register=lambda *a, **k: None,
    )
    assert result.ok is True
    assert enrolled[0][1] == 8101
    # 本机标签写进了 display_name
    assert result.config.display_name == f"{tmp_path.name}-8101"
    assert result.config.label == f"{tmp_path.name}-8101"


def test_import_controller_enrolls_with_empty_name(tmp_path: Path, monkeypatch) -> None:
    """申请节点时**不提交名字** —— 服务器才会按「序号-账号ID」自己生成。

    这是本次改动的关键：名字由服务器生成，本机不参与。
    """
    (tmp_path / "terminal64.exe").write_bytes(b"MZ")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "node_client.exe").write_bytes(b"MZ")

    monkeypatch.setattr(svc.vs, "download_package", lambda *a, **k: None)
    monkeypatch.setattr(svc.vs, "verify_sha256", lambda *a, **k: True)
    monkeypatch.setattr(svc, "require_binding", lambda _p: None)
    monkeypatch.setattr(svc, "read_algo_trading_allowed", lambda _d: True)
    monkeypatch.setattr(svc, "apply_package", lambda *a, **k: (True, "ok"))

    def fake_extract(_zip, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for src in pkg.iterdir():
            (dest / src.name).write_bytes(src.read_bytes())
        return True, "ok"

    monkeypatch.setattr(svc, "extract_package", fake_extract)

    calls: list = []

    class _Session:
        def check(self):
            return None

        def enrolled(self, login, name, server=""):
            calls.append((login, name, server))
            return {"node_id": "nd_x", "mt5_login": login, "name": "1-8101"}

        def apply_node(self, cfg, node):
            cfg.node_id = node["node_id"]
            cfg.mt5_login = node["mt5_login"]
            cfg.name = node["name"]

        def perform(self, action, cfg, fn, **kwargs):
            return fn()

    class _Bridge(_FakeBridge):
        def __init__(self):
            super().__init__()
            self.session = _Session()

    ctrl = ImportController(_Bridge())
    # 客户端版本不由前端选：面板已解析出要部署的版本，导入时直接用。
    ctrl._latest = {"version": "1.0.0", "sha256": ""}
    out = ctrl.start({
        "directory": str(tmp_path),
        "name": "",  # 前端恒传空
        "account": "8101",
        "write_env": False,
    })
    assert out["ok"] is True, out
    for _ in range(200):
        snap = ctrl.task(out["task_id"]).snapshot()
        if snap["done"]:
            break
        time.sleep(0.01)
    assert calls, "没有调用申请节点"
    login, name, _server = calls[0]
    assert login == 8101
    assert name == "", f"申请节点不该带名字，实际传了 {name!r}"
