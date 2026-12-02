# ==========================================
# 本文件用于启动项目的Worker服务
# ==========================================


import asyncio
import logging
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Worker 进程必须导入任务模块：@procrastinate_app.task 装饰器只在模块被导入时执行，
# 不导入则 app.tasks 中没有 "run_analysis"，worker 处理任务时抛 TaskNotFound。
# 这是"副作用导入"（本文件不直接引用其中任何对象），没有 noqa 会被 ruff F401 删除，
# 导致队列整条链路静默失效（历史上 753e532 就发生过一次）。
import app.services.analysis_service  # noqa: F401
from app.core.queue import app as procrastinate_app
from app.utils.db import close_db, init_db

# ==========================================
# 日志与输出配置（放在导入之后、创建 Worker 之前）
# ==========================================
# 1) logging.basicConfig
#    没有它，logging 走 lastResort handler，只放行 WARNING/ERROR。
#    后果：任务失败时能看到 traceback，但任务成功时终端完全静默
#    （Job started / Modal 构建进度 / [image-check] 全是 INFO，会被丢弃）。
# 2) sys.stdout.reconfigure(...)
#    line_buffering=True：print() 在非 TTY（被 uv run 接管）下是块缓冲，不设置则不实时输出。
#    errors="replace"：Windows 控制台默认 GBK，遇到 emoji（🚀）会抛 UnicodeEncodeError，
#    这里兜底成 "?"，避免日志把进程搞崩。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
sys.stdout.reconfigure(line_buffering=True, errors="replace")
sys.stderr.reconfigure(errors="replace")


async def main():
    print("正在打开数据库连接...")
    await procrastinate_app.open_async()
    # 初始化业务数据库连接池
    await init_db()
    print("🚀 Worker 启动中...")
    try:
        await procrastinate_app.run_worker_async()
    finally:
        await close_db()
        await procrastinate_app.close_async()

asyncio.run(main())
