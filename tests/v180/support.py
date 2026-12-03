"""v1.8.0 测试支撑：项目外临时 SQLite + 临时数据目录，不接触生产数据。

若 app 已经在本进程里初始化（例如先跑了 v1.7.0 测试），就复用它的临时库，
只通过 settings 读写当前生效的路径，避免重复绑定引擎。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

if "app.main" not in sys.modules:
    _TMP = Path(tempfile.mkdtemp(prefix="chl_v180_"))
    os.environ["CHENJI_TEST_MODE"] = "1"
    os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'test.db').as_posix()}"
    os.environ["DATA_DIR"] = str(_TMP / "data")
    os.environ["AI_ENABLED"] = "false"
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["SMTP_ENABLED"] = "false"
    os.environ["SMS_ENABLED"] = "false"
    TMP_DIR = _TMP
else:
    from app.config import DATA_DIR as TMP_DIR  # type: ignore

from app.main import app  # noqa: E402
from app.config import LIBRARY_UPLOAD_DIR, settings  # noqa: E402


def auth_cookies(token: str) -> dict:
    return {settings.cookie_name: token}


__all__ = ["app", "settings", "LIBRARY_UPLOAD_DIR", "TMP_DIR", "auth_cookies"]
