"""运行配置：全部可通过环境变量覆盖。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


# SQLite 数据库文件路径。容器内由 docker-compose 指向 /data/teardown.db。
DB_PATH: Path = Path(_env_str("TEARDOWN_DB", str(BASE_DIR / "data" / "teardown.db")))

# 全新数据库时是否写入演示场景（P-02 仅靠 S-A 的关键案例）。
SEED_DEMO: bool = _env_bool("SEED_DEMO", True)

# HTTP 监听端口（仅用于本地脚本提示；容器内固定 8000）。
HTTP_PORT: int = int(_env_str("PORT", "8000"))

APP_TITLE = "撤展开工单服务 · 单场撤展台账"
APP_DESCRIPTION = """
面向单场撤展的支架-展品承托台账与开工单服务。

**核心业务规则**
- 按件登记已就位展品，以及**各自能独立承托它**的支架（任一副即可承重，互为冗余）；落地件承托列表可留空。
- **登记/改填核对（按入账时占用）**：新增或改填非落地在场件时，按当前已入账的在办单占用核对，
  至少要留一副当前可用（未被在办单占用）的支架，否则整笔登记退回（409 `NO_AVAILABLE_STAND`）；
  非落地件承托列表不得为空。沿用原 SQLite 卷，旧账里已经失托的件可以用 `PUT /api/pieces/{code}` 逐件补正。
- 只给**原位件**（未领单、未报拆完）发单/领单；每件同时最多一张在办单。
- **失托件禁领**：某件登记的支架全部被其他在办单占用即为失托，补正承托登记、留出可用支架前不能领单
  （409 `PIECE_STRANDED`）；其他件只要本笔领单不**新增**失托，就可以继续开工，落地件领单不受影响。
- 领单时可指定本单绑定（先行拆除/占用）的支架；领单在 `BEGIN IMMEDIATE` 事务内按**最新已入账状态**核对：
  1. 同一件不能有两张在办单（数据库部分唯一索引兜底）；
  2. 本笔领单不得让任何此前仍有承托的在场件**新增**“失去最后一副可用支架”（409 `LAST_SUPPORT_LOST`，整笔回滚）；
     旧账已存在的失托件不在此拦截，走逐件补正；被领单的件自身也必须保留至少一副未被占用的承托。
- 工人凭**当前单号**报拆完；旧单号/已关闭单的回报一律退回（409）。
- 确认件仍在原位后可撤单：件恢复原位、支架占用资格恢复，随后可重新领单；旧单回报继续被拒。
- `GET /api/checklist` 开拆清单在**单个 SQLite 只读快照事务**内生成，同一份已入账状态下：
  列出**已失托件**与**可领件**（互斥分区）、逐件标明**可绑支架**，并按支架列出拆除后会**新增**的失托件。

所有写操作均落入 SQLite 审计事件表，构成单场撤展记录。
"""
