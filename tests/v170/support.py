"""v1.7.0 测试支撑：在任何 app 导入之前配置项目外的临时数据库与数据目录。

测试只使用临时 SQLite 与虚拟文件，不接触真实生产库、真实上传文件或真实密钥。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

_TMP = Path(tempfile.mkdtemp(prefix="chl_v170_"))
os.environ["CHENJI_TEST_MODE"] = "1"
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'test.db').as_posix()}"
os.environ["DATA_DIR"] = str(_TMP / "data")
os.environ["AI_ENABLED"] = "false"
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["SMTP_ENABLED"] = "false"
os.environ["SMS_ENABLED"] = "false"

TMP_DIR = _TMP


def auth_cookies(token: str) -> dict:
    from app.config import settings

    return {settings.cookie_name: token}
